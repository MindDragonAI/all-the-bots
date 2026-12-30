"""Optional late-answer notifications to a local Hermes API server."""

import http.client
import json
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import quote, urlsplit

from .core import MARKER, read_secret
from .transport import Transport

REQUEST_TIMEOUT = 120
DELIVERY_TIMEOUT = 75
UNAVAILABLE = "That answer was already shown or is unavailable."


class PushHTTPError(ValueError):
    def __init__(self, status):
        self.status = status


class LatePush:
    def __init__(self, bridge):
        self.bridge = bridge
        self.transport = Transport()
        self.workers = []

    def start(self):
        for bot, config in self.bridge.cfg["bots"].items():
            options = config.get("late_push", {})
            if config["delivery"] == "inbox" and options.get("enabled"):
                thread = threading.Thread(
                    target=self.run, args=(bot, options), daemon=True
                )
                thread.start()
                self.workers.append(thread)

    def close(self):
        self.transport.close()
        for thread in self.workers:
            thread.join()

    def claim(self, bot):
        now = time.time()
        with self.bridge.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                db.execute(
                    "SELECT count(*) FROM push_log WHERE bot=? AND time>?",
                    (bot, now - 600),
                ).fetchone()[0]
                >= 10
            ):
                return
            # A forwarded direct question returns to the originating profile.
            # Room answers stay in the room. Standalone replies stay in MCP.
            row = db.execute(
                """SELECT id FROM inbox_messages
                WHERE status='answered' AND delivered_at IS NULL AND reservation IS NULL
                AND kind='direct' AND conversation=?
                AND push_state!='pushed' AND push_attempts<3 AND push_after<=?
                ORDER BY answered_at,id LIMIT 1""",
                ("direct:" + bot, now),
            ).fetchone()
            if not row:
                return
            db.execute("INSERT INTO push_log VALUES(?,?)", (bot, now))
            # Charge before I/O and reserve the full request and confirmation
            # window even if the worker restarts. Failures restore backoff.
            db.execute(
                """UPDATE inbox_messages SET push_attempts=push_attempts+1,
                push_state='push_failed',push_after=? WHERE id=?""",
                (now + REQUEST_TIMEOUT + DELIVERY_TIMEOUT, row["id"]),
            )
            return row["id"]

    def retry_later(self, key):
        with self.bridge.store.db() as db:
            db.execute(
                """UPDATE inbox_messages SET push_after=? + (5 << (push_attempts-1))
                WHERE id=?""",
                (time.time(), key),
            )

    def confirmed(self, key):
        with self.bridge.store.db() as db:
            row = db.execute(
                "SELECT delivered_at,status FROM inbox_messages WHERE id=?", (key,)
            ).fetchone()
            if row and row["delivered_at"] is None and row["status"] != "canceled":
                return False
            if row:
                db.execute(
                    "UPDATE inbox_messages SET push_state='pushed' WHERE id=?", (key,)
                )
            return True

    def run(self, bot, options):
        pending = None
        while pending or not self.bridge.closed.is_set():
            try:
                # Keep the accepted key across database errors. Only retry
                # confirmation until delivery or the asynchronous turn timeout.
                if pending:
                    key, deadline = pending
                    if self.confirmed(key):
                        pending = None
                        continue
                    if self.bridge.closed.is_set():
                        return  # Keep the claim through the in-flight window.
                    if time.monotonic() >= deadline:
                        self.retry_later(key)
                        print("late push failed: delivery unconfirmed", file=sys.stderr)
                        pending = None
                        continue
                else:
                    key = self.claim(bot)
                    if key:
                        try:
                            self.send(options, key)
                        except Exception:
                            self.retry_later(key)
                            raise
                        pending = (key, time.monotonic() + DELIVERY_TIMEOUT)
                        continue
            except (
                OSError,
                sqlite3.Error,
                http.client.HTTPException,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RecursionError,
            ) as exc:
                status = getattr(exc, "status", None)
                suffix = f" HTTP {status}" if type(status) is int else ""
                print(
                    f"late push failed: {type(exc).__name__}{suffix}", file=sys.stderr
                )
                if self.bridge.closed.is_set():
                    return
            if self.bridge.closed.wait(1) and not pending:
                return

    def send(self, options, key):
        secret = read_secret(options["key_file"]).decode("ascii")
        if not secret or not secret.isprintable():
            raise ValueError()
        url = urlsplit(options["url"])
        address = (url.hostname, url.port or (443 if url.scheme == "https" else 80))
        prefix = (
            "/p/" + quote(options["profile"], safe="") if options.get("profile") else ""
        )
        endpoint = prefix + "/api/sessions"
        deadline = time.monotonic() + REQUEST_TIMEOUT

        def call(path, payload=None, limit=4 << 20):
            code, raw = self.transport.request(
                url,
                address,
                "GET" if payload is None else "POST",
                path,
                None if payload is None else json.dumps(payload).encode(),
                {
                    "Authorization": "Bearer " + secret,
                    "Content-Type": "application/json",
                },
                deadline,
                limit,
            )
            if not 200 <= code < 300:
                raise PushHTTPError(code)
            return raw

        def lookup():
            query = "?limit=200&title=Bot%20Chat&include_hidden=1"
            sessions = json.loads(call(endpoint + query))
            if isinstance(sessions, dict):
                sessions = sessions.get("data", sessions.get("sessions"))
            if not isinstance(sessions, list):
                raise ValueError()
            for item in sessions:
                if isinstance(item, dict):
                    title = item.get("title")
                    if isinstance(title, str) and title.strip() == "Bot Chat":
                        return item

        session = lookup()
        if session is None:
            try:
                created = json.loads(call(endpoint, {"title": "Bot Chat"}))
            except PushHTTPError as exc:
                if exc.status not in (400, 409):
                    raise
                session = lookup()
                if session is None:
                    raise
            else:
                session = created.get("session", created)
        session_id = session.get("id") or session.get("session_id")
        if not isinstance(session_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", session_id
        ):
            raise ValueError()
        marker = f"[conduit-bridge-delivery {key}]"
        if not MARKER.fullmatch(marker):
            raise ValueError()
        # A 202 is already queued. Never wait for a body after acceptance.
        call(endpoint + "/" + session_id + "/chat", {"message": marker}, limit=0)
