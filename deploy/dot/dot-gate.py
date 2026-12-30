#!/usr/bin/env python3
"""Expose the dot inbox directly on a private interface."""

import datetime
import hmac
import http.client
import ipaddress
import json
import os
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

REQUEST_DEADLINE = 15
MAX_BODY = 1_000_000
MAX_RESPONSE = 8_000_000
CT = ZoneInfo("America/Chicago")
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
    "/dot/list": ("inbox_check", ()),
    "/dot/claim": ("inbox_claim", ("id",)),
    "/dot/reply": ("inbox_reply", ("id", "text")),
    "/dot/status": ("message_status", ("id",)),
}


def private_ip(name):
    ip = ipaddress.ip_address(os.environ[name])
    if not any(ip in network for network in NETWORKS):
        raise ValueError(f"{name} must be loopback or private")
    return str(ip)


def read_token():
    fd = os.open(
        os.environ["DOT_CONNECTOR_TOKEN_FILE"],
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
    )
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("connector token must be a regular file with mode 0600")
        token = file.read().strip()
    if not token or not all(33 <= c <= 126 for c in token):
        raise ValueError("invalid connector token file")
    return token.decode("ascii")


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
        data = resp.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            return 502, {"ok": False, "error": "oversized upstream response"}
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
            self.handle_one_request()
        finally:
            self.timer.cancel()

    def log_message(self, *args):
        pass  # The default request line can contain sensitive query parameters.

    def dispatch(self, path, query):
        if path not in ROUTES:
            return 404, {"ok": False, "error": "unknown endpoint"}
        try:
            lengths = self.headers.get_all("Content-Length", ["0"])
            if (
                len(lengths) != 1
                or not lengths[0].isdigit()
                or "Transfer-Encoding" in self.headers
            ):
                raise ValueError
            length = int(lengths[0])
            if length > MAX_BODY:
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
        if path == "/dot/status" and "id" not in args:
            args["id"] = parse_qs(query).get("id", [None])[0]
        tool, fields = ROUTES[path]
        if "id" in fields and isinstance(args.get("id"), str):
            self.message_id = args["id"]
        valid_method = self.command == "POST" or (
            self.command == "GET" and path in ("/dot/list", "/dot/status")
        )
        if not valid_method or not all(
            isinstance(args.get(k), str) and args[k].strip() for k in fields
        ):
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

    message_id = None

    def handle_api(self):
        self.close_connection = True
        # BaseHTTPRequestHandler collapses leading slashes in self.path.
        path, _, query = self.requestline.split()[1].partition("?")
        caller = self.client_address[0]
        auth = self.headers.get_all("Authorization", [])
        if caller not in self.server.allowed:
            status, decision = 403, "refused_caller"
            obj = {"ok": False, "error": "forbidden"}
        elif len(auth) != 1 or not hmac.compare_digest(
            auth[0].encode("latin-1"), b"Bearer " + self.server.token.encode()
        ):
            status, decision = 401, "refused_token"
            obj = {"ok": False, "error": "unauthorized"}
        else:
            status, obj = self.dispatch(path, query)
            decision = "dot_api" if path in ROUTES else "unknown_endpoint"

        entry = {
            "caller": caller,
            "method": self.command,
            "path": path if path in ROUTES or path == "/mcp" else "<unknown>",
            "status": status,
            "decision": decision,
        }
        if self.message_id is not None:
            entry["id"] = self.message_id
        for key in ("method", "id"):
            value = entry.get(key, "")
            if len(value) > 256 or self.server.token in value:
                entry[key] = "<redacted>"
        self.server.log(**entry)
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_POST = handle_api

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler sends 501 for every unregistered HTTP verb.
        if code == 501:
            self.handle_api()
        else:
            super().send_error(code)


class Server(ThreadingHTTPServer):
    def __init__(self):
        listen = private_ip("DOT_GATE_LISTEN")
        if ":" in listen:
            self.address_family = socket.AF_INET6
        self.allowed = {
            str(ipaddress.ip_address(item.strip()))
            for item in os.environ["DOT_ALLOWED_CALLERS"].split(",")
            if item.strip()
        }
        if not self.allowed:
            raise ValueError("DOT_ALLOWED_CALLERS must contain at least one IP")
        limit = int(os.getenv("DOT_GATE_MAX_CONNECTIONS", "32"))
        if limit < 1:
            raise ValueError("DOT_GATE_MAX_CONNECTIONS must be positive")
        self.slots = threading.BoundedSemaphore(limit)
        self.upstream = (
            private_ip("DOT_UPSTREAM_HOST"),
            int(os.environ["DOT_UPSTREAM_PORT"]),
        )
        self.upstream_timeout = float(os.getenv("DOT_UPSTREAM_TIMEOUT_S", "30"))
        self.token = read_token()
        self.log_file = None
        self.log_lock = threading.Lock()
        super().__init__((listen, int(os.getenv("DOT_GATE_PORT", "18802"))), Handler)
        try:
            if path := os.getenv("DOT_GATE_LOG"):
                fd = os.open(
                    path, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600
                )
                self.log_file = os.fdopen(fd, "a", buffering=1)
                os.fchmod(fd, 0o600)
            self.log(event="gate_start")
        except BaseException:
            self.server_close()
            raise

    def log(self, **entry):
        entry["time"] = datetime.datetime.now(CT).isoformat(timespec="seconds")
        with self.log_lock:
            (self.log_file or sys.stderr).write(json.dumps(entry) + "\n")

    def server_close(self):
        super().server_close()
        if self.log_file:
            self.log_file.close()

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

    def handle_error(self, request, client_address):
        self.log(event="connection_error", error=type(sys.exc_info()[1]).__name__)


if __name__ == "__main__":
    with Server() as server:
        server.serve_forever()
