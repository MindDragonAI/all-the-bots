"""Pinned-address webhook verification and asynchronous delivery."""

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import secrets
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .core import PRIVATE_NETWORKS
from .inbox import audit
from .transport import Transport

NAME = "inbox.message.created"
FIELDS = "message_id bot conversation kind room sender created_at".split()


class EventError(ValueError):
    pass


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def event_schema():
    return dict(
        name=NAME,
        delivery=["webhook"],
        inputSchema={"type": "object", "properties": {}},
        payloadSchema={
            "type": "object",
            "required": FIELDS,
            "properties": {
                k: {
                    "type": ["string", "null"]
                    if k == "room"
                    else "number"
                    if k == "created_at"
                    else "string"
                }
                for k in FIELDS
            },
        },
    )


class Events:
    def __init__(self, bridge):
        self.bridge = bridge
        self.transport = Transport()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.capacity = threading.BoundedSemaphore(64)

    def shutdown(self):
        self.transport.close()
        self.pool.shutdown(wait=True, cancel_futures=True)

    def post(self, url, secret, sub, key, obj, deadline=None):
        deadline = deadline or time.monotonic() + 10
        u = urlsplit(url)
        cfg = self.bridge.cfg
        if (
            not u.hostname
            or u.username is not None
            or "#" in url
            or any(ord(c) < 33 or c == "\\" for c in url)
        ):
            raise EventError("invalid callback URL")
        if u.scheme not in ("http", "https"):
            raise EventError("invalid callback scheme")
        port = u.port or (443 if u.scheme == "https" else 80)
        addresses = self.transport.resolve(u.hostname, port, deadline)
        scopes = set()
        for addr in addresses:
            ip = ipaddress.ip_address(addr[4][0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if ip.is_loopback or any(ip in network for network in PRIVATE_NETWORKS):
                if not cfg["events_allow_private"] and not (
                    ip.is_loopback and cfg["events_allow_loopback_for_tests"]
                ):
                    raise EventError("callback address refused")
                scopes.add("private")
            elif ip.is_global and not ip.is_multicast and u.scheme == "https":
                scopes.add("public")
            else:
                raise EventError("callback address refused")
        if len(scopes) != 1:
            raise EventError("callback address refused")
        target = addresses[0][4]
        body = json.dumps(obj, separators=(",", ":")).encode()
        ts = str(int(time.time()))
        sig = hmac.digest(
            base64.b64decode(secret[6:], validate=True),
            key.encode() + b"." + ts.encode() + b"." + body,
            "sha256",
        )
        headers = {
            "Content-Type": "application/json",
            "webhook-id": key,
            "webhook-timestamp": ts,
            "webhook-signature": "v1," + base64.b64encode(sig).decode(),
            "X-MCP-Subscription-Id": sub,
        }
        # Only the numeric address goes to connect. Host and TLS SNI use the
        # original hostname even if DNS changes after validation.
        return self.transport.request(
            u,
            target,
            "POST",
            (u.path or "/") + ("?" + u.query if u.query else ""),
            body,
            headers,
            deadline,
            65537,
        )

    def manage(self, bot, method, p):
        if method == "events/unsubscribe":
            with self.bridge.store.db() as db:
                if not db.execute(
                    "DELETE FROM subscriptions WHERE id=? AND bot=?", (p["id"], bot)
                ).rowcount:
                    raise ValueError()
            return {}
        d = p["delivery"]
        args = p.get("arguments", {})
        if p["name"] != NAME or args != {} or d["mode"] != "webhook":
            raise ValueError()
        secret = d["secret"]
        if (
            not secret.startswith("whsec_")
            or not 24 <= len(base64.b64decode(secret[6:], validate=True)) <= 64
        ):
            raise ValueError()
        sub = hashlib.sha256(
            json.dumps([bot, d["url"], NAME, args], sort_keys=True).encode()
        ).hexdigest()
        challenge = secrets.token_urlsafe(32)
        try:
            status, raw = self.post(
                d["url"],
                secret,
                sub,
                secrets.token_urlsafe(18),
                dict(type="verification", challenge=challenge),
            )
            echoed = json.loads(raw)["challenge"]
            if not 200 <= status < 300 or not hmac.compare_digest(challenge, echoed):
                raise ValueError()
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            raise EventError("callback did not verify") from exc
        expiry = time.time() + 7 * 86400
        with self.bridge.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM subscriptions WHERE expiry<=?", (time.time(),))
            if (
                db.execute(
                    "SELECT count(*) FROM subscriptions WHERE bot=? AND id!=?",
                    (bot, sub),
                ).fetchone()[0]
                >= self.bridge.cfg["events_max_subscriptions"]
            ):
                raise EventError("subscription limit reached")
            db.execute(
                "INSERT OR REPLACE INTO subscriptions VALUES(?,?,?,?,?,1)",
                (sub, bot, d["url"], secret, expiry),
            )
        return dict(id=sub, refreshBefore=stamp(expiry), cursor=None, truncated=False)

    def notify(self, key):
        try:
            self._notify(key)
        except sqlite3.Error:
            # Enqueue has committed. Even the drop audit must not wait on a writer.
            print("event notification dropped, database unavailable", file=sys.stderr)

    def _notify(self, key):
        with self.bridge.store.db() as db:
            db.execute("PRAGMA busy_timeout=0")
            row = db.execute(
                "SELECT id AS message_id,bot,conversation,kind,room,sender,created_at FROM inbox_messages WHERE id=?",
                (key,),
            ).fetchone()
            if row is None:
                return
            subs = db.execute(
                "SELECT * FROM subscriptions WHERE verified=1 AND bot=? AND expiry>?",
                (row["bot"], time.time()),
            ).fetchall()
        for sub in subs:
            if not self.capacity.acquire(blocking=False):
                with self.bridge.store.db() as db:
                    db.execute("PRAGMA busy_timeout=0")
                    audit(db, "bridge", NAME, key, row["bot"], None, None, "dropped")
                return
            try:
                future = self.pool.submit(self.deliver, dict(sub), dict(row))
            except RuntimeError:
                self.capacity.release()
                if self.bridge.closed.is_set():
                    return
                raise
            future.add_done_callback(lambda _: self.capacity.release())

    def deliver(self, sub, data):
        event = secrets.token_urlsafe(24)
        obj = dict(
            eventId=event,
            name=NAME,
            timestamp=stamp(time.time()),
            data=data,
            cursor=None,
        )
        deadline = time.monotonic() + 10
        for delay in (0, 1, 2, 4):
            if time.monotonic() + delay >= deadline:
                return
            if self.bridge.closed.wait(delay):
                return
            try:
                status, _ = self.post(
                    sub["url"], sub["secret"], sub["id"], event, obj, deadline
                )
                if status < 500 and status not in (408, 429):
                    return
            except (OSError, http.client.HTTPException):
                continue
            except ValueError:
                return
