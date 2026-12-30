import http.client
import importlib.util
import io
import json
import socket
import struct
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import Mock

import pytest

from conduit_dev_bridge.selftest import transport

spec = importlib.util.spec_from_file_location(
    "muse_gate", Path(__file__).resolve().parents[1] / "deploy/muse/muse-gate.py"
)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

V1 = b"PROXY TCP4 100.64.1.2 100.64.1.3 1111 18768\r\n"
V2 = (
    gate.SIG2
    + struct.pack("!BBH", 0x21, 0x11, 12)
    + socket.inet_aton("100.64.1.2")
    + bytes(8)
)


class MemorySocket:
    """Feed a PROXY preamble and raw HTTP request through the real handler."""

    def __init__(self, data):
        self.reader = io.BytesIO(data)
        self.output = bytearray()

    def recv(self, size, flags=0):
        pos = self.reader.tell()
        data = self.reader.read(size)
        if flags == socket.MSG_PEEK:
            self.reader.seek(pos)
        return data

    def sendall(self, data):
        self.output.extend(data)

    def settimeout(self, timeout):
        pass

    def makefile(self, mode, buffering=-1):
        return self.reader


@pytest.mark.parametrize(
    "header, expected",
    [
        (V1, (False, None)),
        (V2, (True, "100.64.1.2")),
        (
            gate.SIG2
            + struct.pack("!BBH", 0x21, 0x21, 36)
            + socket.inet_pton(socket.AF_INET6, "fd00::1")
            + bytes(20),
            (True, "fd00::1"),
        ),
        (gate.SIG2 + bytes([0x20, 0, 0, 0]), (True, None)),
        (b"", (False, None)),
    ],
)
def test_proxy(header, expected):
    server = MemorySocket(header + b"GET / HTTP/1.1\r\n\r\n")
    assert gate.read_proxy_header(server) == expected
    assert server.recv(3) == (b"PRO" if header == V1 else b"GET")


@contextmanager
def running(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class FakeConnector(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers["Authorization"], body))
        self.send_response(self.server.status)
        self.end_headers()
        self.wfile.write(self.server.response)


@pytest.fixture
def api(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("test-connector-value\n")
    lookup = Mock()
    lookup.return_value.stdout = json.dumps({"Node": {"Tags": ["tag:muse"]}})
    monkeypatch.setattr(gate.subprocess, "run", lookup)
    monkeypatch.delenv("MUSE_REQUIRED_TAG", raising=False)
    monkeypatch.setenv("MUSE_GATE_PORT", "0")
    monkeypatch.setenv("MUSE_CONNECTOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("MUSE_UPSTREAM_HOST", "127.0.0.1")
    with (
        transport() as (server_type, _),
        running(server_type(("127.0.0.1", 0), FakeConnector)) as upstream,
    ):
        upstream.status = 200
        upstream.calls = []
        upstream.response = b'{"result":{"structuredContent":{"done":true}}}'
        monkeypatch.setenv("MUSE_UPSTREAM_PORT", str(upstream.server_address[1]))
        monkeypatch.setattr(gate.ThreadingHTTPServer, "__init__", lambda *args: None)
        server = gate.Server()

        def request(path, method="GET", body=None, proxy=V2):
            data = json.dumps(body).encode() if body is not None else b""
            sock = MemorySocket(
                proxy
                + (
                    f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
                    "Authorization: Bearer test-connector-value\r\n"
                    f"Content-Length: {len(data)}\r\n\r\n"
                ).encode()
                + data
            )
            gate.Handler(sock, ("127.0.0.1", 1), server)
            with http.client.HTTPResponse(MemorySocket(sock.output)) as response:
                response.begin()
                return response.status, json.loads(response.read())

        request.server = server
        yield request, upstream, lookup


def test_admission(api):
    request, upstream, lookup = api
    assert request("/muse/list", proxy=b"")[0] == 403
    lookup.assert_not_called()
    lookup.return_value.stdout = '{"Node":{"Tags":["tag:other"]}}'
    assert request("/muse/list", proxy=V1)[0] == 403
    lookup.assert_not_called()
    sock = MemorySocket(V2)  # No HTTP request line at all.
    gate.Handler(sock, ("127.0.0.1", 1), request.server)
    assert sock.output.startswith(b"HTTP/1.1 403 ")
    assert json.loads(sock.output.split(b"\r\n\r\n")[1]) == {
        "ok": False,
        "error": "forbidden",
    }
    assert lookup.call_args.args[0] == ["tailscale", "whois", "--json", "100.64.1.2"]
    lookup.side_effect = TimeoutError
    assert request("/muse/list")[0] == 403
    assert lookup.call_count == 1
    assert not upstream.calls


def test_cache_expiry_and_ip_scope(api, monkeypatch):
    request, _, lookup = api
    clock = Mock(return_value=10)
    monkeypatch.setattr(gate.time, "monotonic", clock)
    assert request("/muse/list")[0] == 200
    lookup.side_effect = TimeoutError
    assert request("/muse/list")[0] == 200
    assert request.server.tags_for("100.64.1.4") == []
    clock.return_value += gate.WHOIS_TTL
    assert request("/muse/list")[0] == 403
    assert lookup.call_count == 3


def test_fragmented_header():
    class Fragmented(MemorySocket):
        def recv(self, size, flags=0):
            return super().recv(min(size, 2), flags)

    sock = Fragmented(V2 + b"GET")
    assert gate.read_proxy_header(sock) == (True, "100.64.1.2")
    assert sock.reader.read() == b"GET"
    with pytest.raises(ConnectionError):
        gate.read_proxy_header(Fragmented(V2[:11]))


@pytest.mark.parametrize("partial", [V2[:5], V2 + b"GET /muse/list HTTP/1.1\r\nHost: "])
def test_deadline_and_connection_limit(api, monkeypatch, partial):
    _, upstream, _ = api
    monkeypatch.setenv("MUSE_GATE_MAX_CONNECTIONS", "1")
    monkeypatch.setattr(gate, "REQUEST_DEADLINE", 0.2)
    server = gate.Server()
    server.RequestHandlerClass = gate.Handler
    addr = ("127.0.0.1", 1)
    interrupted = threading.Event()

    class StalledReader(io.BytesIO):
        def read(self, size=-1):
            data = super().read(size)
            if not data:
                interrupted.wait(2)
            return data

        def readline(self, size=-1):
            data = super().readline(size)
            if not data.endswith(b"\n"):
                interrupted.wait(2)
            return data

    peer = MemorySocket(partial)
    peer.reader = StalledReader(partial)
    peer.shutdown = lambda how: interrupted.set()
    peer.close = Mock()
    server.process_request(peer, addr)
    rejected = Mock()
    server.process_request(rejected, addr)
    rejected.close.assert_called_once()
    assert interrupted.wait(1)
    assert server.slots.acquire(timeout=1)
    peer.close.assert_called_once()
    assert not upstream.calls


def test_rejected_routes(api):
    request, upstream, _ = api
    for path in ("/mcp", "/other", "/muse/unknown"):
        status, obj = request(path, "POST", {})
        assert status == 404 and "/muse/status" in obj["error"]
    for path, method, data in [
        ("/muse/claim", "GET", {"id": "a"}),
        ("/muse/reply", "POST", {"id": "a"}),
        ("/muse/status", "GET", None),
        ("/muse/list", "POST", []),
    ]:
        assert request(path, method, data)[0] == 400
    assert not upstream.calls


def test_mapping_and_logs(api, capsys):
    request, upstream, _ = api
    msg = {"id": "a", "text": "private body"}
    for path, method, body, name, args in [
        ("list", "GET", None, "inbox_check", {}),
        ("list", "POST", msg, "inbox_check", {}),
        ("claim", "POST", msg, "inbox_claim", {"id": "a"}),
        ("reply", "POST", msg, "inbox_reply", msg),
        ("status?id=a&text=private-query", "GET", None, "message_status", {"id": "a"}),
        ("status", "POST", msg, "message_status", {"id": "a"}),
    ]:
        assert request("/muse/" + path, method, body) == (
            200,
            {"ok": True, "result": {"done": True}},
        )
        assert upstream.calls.pop() == (
            "/mcp",
            "Bearer test-connector-value",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
        )
    logs = capsys.readouterr().err
    assert "test-connector-value" not in logs and "private" not in logs
    entries = [json.loads(line) for line in logs.splitlines()]
    assert len(entries) == 6
    for entry in entries:
        assert entry["caller"] == "100.64.1.2"
        assert entry["tags"] == ["tag:muse"]
        assert entry["status"] == 200 and entry["decision"] == "json_api"


def test_tool_errors(api):
    request, upstream, _ = api
    upstream.response = b'event: message\ndata: {"result":{"isError":true,"content":[{"text":"123"}]}}\n\n'
    assert request("/muse/list") == (409, {"ok": False, "result": 123})
    upstream.response = b"invalid"
    assert request("/muse/list")[0] == 502


def test_upstream_addresses():
    for ip in (
        "127.0.0.1",
        "::1",
        "100.127.255.255",
        "fd00::1",
        "192.168.1.2",
        "172.16.0.1",
        "10.1.2.3",
    ):
        assert gate.upstream_host(ip) == ip
    for host in ("100.128.0.1", "0.0.0.0", "example.com", "169.254.1.2", "2001:db8::1"):
        with pytest.raises(ValueError):
            gate.upstream_host(host)


@pytest.mark.parametrize("status", [101, 103, 201, 204, 304, 401, 503])
def test_upstream_status(api, status):
    request, upstream, _ = api
    upstream.status = status
    upstream.response = b""
    assert request("/muse/list") == (
        502,
        {"ok": False, "error": f"upstream status {status}"},
    )


def test_rpc_error_is_string(api):
    request, upstream, _ = api
    upstream.response = b'{"error":{"code":-1,"message":"invalid"}}'
    status, obj = request("/muse/list")
    assert status == 502 and obj["ok"] is False and isinstance(obj["error"], str)
