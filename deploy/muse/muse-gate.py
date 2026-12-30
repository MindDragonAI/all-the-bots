#!/usr/bin/env python3
"""Expose only the Muse inbox API behind a trusted Tailscale Serve listener."""

import datetime
import http.client
import ipaddress
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

REQUEST_DEADLINE = 15
WHOIS_TTL = 30
CT = ZoneInfo("America/Chicago")
SIG2 = b"\r\n\r\n\x00\r\nQUIT\n"
NETWORKS = tuple(
    map(
        ipaddress.ip_network,
        (
            "127.0.0.0/8",
            "::1/128",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "100.64.0.0/10",
            "fc00::/7",
        ),
    )
)
ROUTES = {
    "/muse/list": ("inbox_check", ()),
    "/muse/claim": ("inbox_claim", ("id",)),
    "/muse/reply": ("inbox_reply", ("id", "text")),
    "/muse/status": ("message_status", ("id",)),
}


def upstream_host(value):
    ip = ipaddress.ip_address(value)
    if not any(ip in network for network in NETWORKS):
        raise ValueError("MUSE_UPSTREAM_HOST must be loopback or private")
    return str(ip)


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed during PROXY header")
        buf += chunk
    return buf


def read_proxy_header(sock):
    """Return (via_serve, src_ip)."""
    # Consume matching fragments so the next peek blocks for new data
    # and can detect EOF even after a partial signature.
    hdr = b""
    while len(hdr) < 16:
        part = sock.recv(16 - len(hdr), socket.MSG_PEEK)
        if not part:
            raise ConnectionError("closed during PROXY header")
        if not SIG2.startswith((hdr + part)[: len(SIG2)]):
            return False, None
        hdr += recv_exact(sock, len(part))
    ver_cmd, fam, length = struct.unpack("!BBH", hdr[12:])
    if ver_cmd != 0x21:  # Only v2 PROXY carries a usable caller.
        return True, None
    body = recv_exact(sock, length)
    if fam == 0x11 and len(body) >= 12:
        return True, socket.inet_ntop(socket.AF_INET, body[:4])
    if fam == 0x21 and len(body) >= 36:
        return True, socket.inet_ntop(socket.AF_INET6, body[:16])
    return True, None


def whois(ip):
    try:
        out = subprocess.run(
            ["tailscale", "whois", "--json", ip],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        tags = json.loads(out.stdout)["Node"]["Tags"]
        if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
            return tags
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    return []


def mcp_tool(server, tool, args):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }
    conn = http.client.HTTPConnection(*server.upstream, timeout=server.upstream_timeout)
    try:
        conn.request(
            "POST",
            "/mcp",
            json.dumps(payload).encode(),
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + server.token,
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            return 502, {"ok": False, "error": f"upstream status {resp.status}"}
        data = resp.read()
    finally:
        conn.close()
    raw = data.decode(errors="replace")
    if raw.lstrip().startswith(("event:", "data:")):
        for line in raw.splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                break
    try:
        res = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 502, {"ok": False, "error": "bad upstream response"}
    if (
        not isinstance(res, dict)
        or "error" in res
        or not isinstance(res.get("result"), dict)
    ):
        return 502, {"ok": False, "error": "bad upstream response"}
    result = res["result"]
    out = result.get("structuredContent")
    if out is None:
        try:
            out = json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            out = result
    is_err = bool(result.get("isError", False))
    return (409 if is_err else 200), {"ok": not is_err, "result": out}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    timeout = REQUEST_DEADLINE

    def expire(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def handle(self):
        # A socket timeout alone resets every time another byte arrives.
        self.deadline = time.monotonic() + REQUEST_DEADLINE
        self.timer = threading.Timer(REQUEST_DEADLINE, self.expire)
        self.timer.start()
        try:
            _, self.caller = read_proxy_header(self.connection)
            self.tags = self.server.tags_for(self.caller) if self.caller else []
            if not self.caller or self.server.required_tag not in self.tags:
                # Supply the response context normally set by parse_request.
                self.request_version = self.protocol_version
                self.requestline = ""
                self.command = None
                self.respond("", 403, {"ok": False, "error": "forbidden"}, "refused")
                return
            self.handle_one_request()
        finally:
            self.timer.cancel()

    def log_message(self, *args):
        pass  # The default request line can contain sensitive query parameters.

    def dispatch(self, path, query):
        if path not in ROUTES:
            return 404, {
                "ok": False,
                "error": "unknown endpoint; use /muse/list, /muse/claim, /muse/reply, /muse/status",
            }
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError
            if length > 1_000_000:
                return 413, {"ok": False, "error": "too large"}
            body = self.rfile.read(length)
            if time.monotonic() >= self.deadline:
                raise TimeoutError
            if len(body) != length:
                raise ValueError
            self.timer.cancel()  # Upstream calls have a separate timeout.
            args = json.loads(body.decode()) if length else {}
            if not isinstance(args, dict):
                raise TypeError
        except (ValueError, TypeError, RecursionError):
            return 400, {"ok": False, "error": "body must be a JSON object"}
        if "id" not in args:
            args["id"] = parse_qs(query).get("id", [None])[0]
        tool, fields = ROUTES[path]
        valid_method = self.command == "POST" or (
            self.command == "GET" and path in ("/muse/list", "/muse/status")
        )
        if not valid_method or not all(isinstance(args.get(k), str) for k in fields):
            return 400, {"ok": False, "error": "bad method or missing id/text"}
        try:
            return mcp_tool(self.server, tool, {k: args[k] for k in fields})
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            TypeError,
            AttributeError,
            RecursionError,
        ):
            return 502, {"ok": False, "error": "bad upstream response"}

    def handle_api(self):
        self.close_connection = True
        path, _, query = self.path.partition("?")
        status, obj = self.dispatch(path, query)
        decision = "json_api" if path in ROUTES else "unknown_endpoint"
        self.respond(path, status, obj, decision)

    def respond(self, path, status, obj, decision):
        entry = {
            "time": datetime.datetime.now(CT).isoformat(timespec="seconds"),
            "caller": self.caller or self.client_address[0],
            "tags": self.tags,
            "path": path if path in ROUTES or path == "/mcp" else "<unknown>",
            "status": status,
            "decision": decision,
        }
        sys.stderr.write(json.dumps(entry) + "\n")
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_POST = do_DELETE = do_OPTIONS = do_HEAD = do_PUT = do_PATCH = handle_api


class Server(ThreadingHTTPServer):
    def __init__(self):
        limit = int(os.getenv("MUSE_GATE_MAX_CONNECTIONS", "32"))
        if limit < 1:
            raise ValueError("MUSE_GATE_MAX_CONNECTIONS must be positive")
        self.slots = threading.BoundedSemaphore(limit)
        self.cache = {}
        self.lookups = set()
        self.condition = threading.Condition()
        self.upstream = (
            upstream_host(os.environ["MUSE_UPSTREAM_HOST"]),
            int(os.environ["MUSE_UPSTREAM_PORT"]),
        )
        self.upstream_timeout = float(os.getenv("MUSE_UPSTREAM_TIMEOUT_S", "30"))
        self.required_tag = os.getenv("MUSE_REQUIRED_TAG", "tag:muse")
        self.token = Path(os.environ["MUSE_CONNECTOR_TOKEN_FILE"]).read_text().strip()
        if not self.token or not self.token.isascii() or not self.token.isprintable():
            raise ValueError("invalid connector token file")
        super().__init__(
            ("127.0.0.1", int(os.getenv("MUSE_GATE_PORT", "18769"))), Handler
        )

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def tags_for(self, ip):
        # Share concurrent misses for one IP without blocking other callers.
        with self.condition:
            self.condition.wait_for(lambda: ip not in self.lookups)
            cached = self.cache.get(ip)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            self.lookups.add(ip)
        try:
            tags = whois(ip)
            with self.condition:
                self.cache.pop(ip, None)
                if len(self.cache) >= 1024:
                    del self.cache[next(iter(self.cache))]
                self.cache[ip] = (time.monotonic() + WHOIS_TTL, tags)
            return tags
        finally:
            with self.condition:
                self.lookups.remove(ip)
                self.condition.notify_all()

    def handle_error(self, request, client_address):
        # Never include exception details from the HTTP client or request.
        sys.stderr.write(
            json.dumps(
                {"event": "connection_error", "error": type(sys.exc_info()[1]).__name__}
            )
            + "\n"
        )


if __name__ == "__main__":
    with Server() as server:
        server.serve_forever()
