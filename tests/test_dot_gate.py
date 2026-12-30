import datetime
import http.client
import importlib.util
import json
import stat
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import Mock

import pytest

from conduit_dev_bridge.core import load
from conduit_dev_bridge.selftest import transport

DOT = Path(__file__).resolve().parents[1] / "deploy/dot"
spec = importlib.util.spec_from_file_location("dot_gate", DOT / "dot-gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
TOKEN = "test-dot-connector"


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


class Connector(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers["Authorization"], data))
        self.send_response(self.server.status)
        self.end_headers()
        self.wfile.write(self.server.reply)


@pytest.fixture
def config(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text(TOKEN + "\n")
    token.chmod(0o600)
    env = {
        "GATE_LISTEN": "127.0.0.1",
        "GATE_PORT": "0",
        "CONNECTOR_TOKEN_FILE": str(token),
        "ALLOWED_CALLERS": "100.64.1.1, 127.0.0.1",
        "UPSTREAM_HOST": "127.0.0.1",
        "UPSTREAM_PORT": "18801",
        "GATE_LOG": str(tmp_path / "gate.log"),
    }
    for name, value in env.items():
        monkeypatch.setenv("DOT_" + name, value)
    return tmp_path


@pytest.fixture
def api(config, monkeypatch):
    with (
        transport() as (server_type, mode),
        running(server_type(("127.0.0.1", 0), Connector)) as upstream,
    ):
        upstream.status = 200
        upstream.reply = b'{"result":{"structuredContent":{"done":true}}}'
        upstream.calls = []
        monkeypatch.setenv("DOT_UPSTREAM_PORT", str(upstream.server_address[1]))
        if mode == "pipes":
            # Use the same handler and configuration without binding TCP.
            monkeypatch.setattr(gate.ThreadingHTTPServer, "__init__", lambda *a: None)
            monkeypatch.setattr(
                gate.ThreadingHTTPServer, "server_close", lambda self: None
            )
        with gate.Server() as server:
            listener = server
            if mode == "pipes":
                listener = server_type(
                    ("127.0.0.1", 0),
                    lambda sock, addr, _: gate.Handler(sock, addr, server),
                )
            with running(listener):

                def request(path, method="GET", body=None, token=TOKEN, headers=None):
                    conn = http.client.HTTPConnection(
                        *listener.server_address, timeout=3
                    )
                    try:
                        headers = dict(headers or {})
                        if token:
                            headers["Authorization"] = "Bearer " + token
                        if isinstance(body, dict):
                            body = json.dumps(body)
                        conn.request(method, path, body, headers)
                        response = conn.getresponse()
                        assert response.getheader("Connection") == "close"
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()

                yield request, upstream, server


def test_routes_and_log(api, config):
    request, upstream, _ = api
    for method, path, body, tool, args in [
        ("GET", "/dot/list", None, "inbox_check", {}),
        ("POST", "/dot/list", {"bot": "muse"}, "inbox_check", {}),
        ("POST", "/dot/claim", {"id": "a"}, "inbox_claim", {"id": "a"}),
        (
            "POST",
            "/dot/reply",
            {"id": "a", "text": "private-text"},
            "inbox_reply",
            {"id": "a", "text": "private-text"},
        ),
        ("GET", "/dot/status?id=a", None, "message_status", {"id": "a"}),
        ("POST", "/dot/status", {"id": "a"}, "message_status", {"id": "a"}),
    ]:
        assert request(path, method, body) == (
            200,
            {"ok": True, "result": {"done": True}},
        )
        assert upstream.calls.pop() == (
            "/mcp",
            "Bearer " + TOKEN,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            },
        )
    log = config / "gate.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    raw = log.read_text()
    assert TOKEN not in raw and "private-text" not in raw and "?id" not in raw
    entries = list(map(json.loads, raw.splitlines()))
    assert entries[0]["event"] == "gate_start"
    assert len(entries) == 7
    for entry in entries:
        stamp = datetime.datetime.fromisoformat(entry["time"])
        assert stamp.utcoffset() == stamp.astimezone(gate.CT).utcoffset()
    assert all(e["id"] == "a" for e in entries[3:])


def test_refusals(api, config):
    request, upstream, server = api
    assert request("/dot/list", token=None)[0] == 401
    assert request("/dot/list", token="bad-secret")[0] == 401
    for path in ("/mcp", "/muse/list", "/dot/private-text?token=bad-secret"):
        assert request(path)[0] == 404
    server.allowed = {"100.64.1.1"}
    assert (
        request("/dot/list", token=None, headers={"X-Forwarded-For": "100.64.1.1"})[0]
        == 403
    )
    assert not upstream.calls
    raw = (config / "gate.log").read_text()
    assert not any(secret in raw for secret in (TOKEN, "bad-secret", "private-text"))
    entries = list(map(json.loads, raw.splitlines()))[1:]
    assert [e["decision"] for e in entries] == ["refused_token"] * 2 + [
        "unknown_endpoint"
    ] * 3 + ["refused_caller"]
    assert [e["path"] for e in entries[2:5]] == ["/mcp", "<unknown>", "<unknown>"]


def test_invalid_requests(api):
    request, upstream, _ = api
    for method, path, body in [
        ("POST", "/dot/list", "["),
        ("POST", "/dot/list", "[]"),
        ("GET", "/dot/claim?id=a", None),
        ("POST", "/dot/claim", {"id": 123}),
        ("POST", "/dot/reply", {"id": "a"}),
        ("POST", "/dot/reply", {"id": "a", "text": ""}),
        ("GET", "/dot/status", None),
        ("DELETE", "/dot/list", None),
        ("TRACE", "/dot/status?id=a", None),
    ]:
        assert request(path, method, body)[0] == 400
    assert request("/dot/list", headers={"Content-Length": "1000001"})[0] == 413
    assert not upstream.calls


def test_connector_failures(api):
    request, upstream, _ = api
    upstream.reply = b'data: {"result":{"isError":true,"content":[{"text":"{}"}]}}\n\n'
    assert request("/dot/list") == (409, {"ok": False, "result": {}})
    for upstream.reply in (b"secret", b'{"error":"secret"}', b"[]"):
        assert request("/dot/list") == (
            502,
            {"ok": False, "error": "bad upstream response"},
        )
    upstream.status = 401
    assert request("/dot/list")[0] == 502


@pytest.mark.parametrize(
    "name,value",
    [
        ("GATE_LISTEN", "8.8.8.8"),
        ("GATE_LISTEN", "0.0.0.0"),
        ("ALLOWED_CALLERS", " , "),
        ("UPSTREAM_HOST", "8.8.4.4"),
        ("GATE_MAX_CONNECTIONS", "0"),
    ],
)
def test_bad_configuration(config, monkeypatch, name, value):
    monkeypatch.setenv("DOT_" + name, value)
    with pytest.raises(ValueError):
        gate.Server()


def test_token_permissions(config):
    (config / "token").chmod(0o644)
    with pytest.raises(ValueError):
        gate.Server()


def test_cap(api):
    _, _, server = api
    server.slots = threading.BoundedSemaphore(1)
    server.slots.acquire()
    sock = Mock()
    server.process_request(sock, ("127.0.0.1", 1))
    sock.close.assert_called_once()


def test_bridge_example():
    cfg = load(DOT / "config.example.json")
    assert list(cfg["bots"]) == ["dot"]
    assert cfg["bots"]["dot"]["late_push"]["profile"] == "dot"
    assert cfg["inbox_claim_lease_s"] == 1800


def test_exact_path_and_redaction(api, config):
    request, upstream, _ = api
    assert request("//dot/list")[0] == 404
    assert not upstream.calls
    assert request("/dot/status?id=" + TOKEN)[0] == 200
    assert TOKEN not in (config / "gate.log").read_text()


def test_expired_request_never_reaches_connector(api, monkeypatch):
    request, upstream, _ = api
    monkeypatch.setattr(gate, "REQUEST_DEADLINE", 0.1)
    # Simulate the deadline passing as the body is read, before the timer runs.
    clock = Mock()
    clock.monotonic.side_effect = [0, 0.2]
    monkeypatch.setattr(gate, "time", clock)
    with pytest.raises(http.client.RemoteDisconnected):
        request("/dot/claim", "POST", {"id": "a"})
    assert not upstream.calls
