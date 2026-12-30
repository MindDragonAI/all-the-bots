import http.client
import io
import json
import runpy
import shutil
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

HELPER = Path(__file__).resolve().parents[1] / "deploy/dot/dot-inbox"
TOKEN = "connector-secret"


@pytest.fixture
def client(tmp_path, monkeypatch, capsys):
    helper = tmp_path / "dot-inbox"
    shutil.copy(HELPER, helper)
    assert helper.stat().st_mode & 0o111
    credential = tmp_path / "dot.credential"
    credential.write_text(TOKEN + "\n")
    credential.chmod(0o600)
    (tmp_path / "replies").mkdir()
    monkeypatch.setenv("DOT_GATE_URL", "http://127.0.0.1:1234")
    factory = Mock()
    monkeypatch.setattr(http.client, "HTTPConnection", factory)
    response = factory.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = (
        b'{"ok":true,"result":{"messages":[{"id":"a"},{"id":"b"}]}}'
    )
    main = runpy.run_path(str(helper))["main"]

    def invoke(*args, stdin="", code=0, log_error=False):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode())))
        assert main(list(args)) == code
        out, err = capsys.readouterr()
        assert not err and TOKEN not in out
        result = json.loads(out)
        assert result["ok"] == (code == 0)
        if log_error:
            assert result["log_error"] == "cannot write local log"
            return result
        raw = (tmp_path / "dot-inbox.log.jsonl").read_text()
        assert TOKEN not in raw and "private-text" not in raw
        log = json.loads(raw.splitlines()[-1])
        assert log["ok"] == result["ok"]
        assert set(log) == {"time", "command", "id", "ok", "http"}
        return result

    return invoke, factory


@pytest.mark.parametrize(
    "source",
    [("--text", "private-text ☃\n\n"), ("--stdin",), ("--reply-file", "answer")],
)
def test_reply(client, tmp_path, source):
    invoke, factory = client
    text = "private-text ☃\n\n"
    (tmp_path / "replies/answer").write_text(text)
    invoke("--bot", "ignored", "reply", "--id", "a", "--json", *source, stdin=text)
    factory.assert_called_once_with("127.0.0.1", 1234, timeout=60)
    method, path, body, headers = factory.return_value.request.call_args.args
    assert (method, path) == ("POST", "/dot/reply")
    assert headers["Authorization"] == "Bearer " + TOKEN
    assert json.loads(body) == {"id": "a", "text": text[:-1]}


@pytest.mark.parametrize("value", [None, "", "   "])
def test_gate_url_required(client, monkeypatch, tmp_path, value):
    invoke, factory = client
    if value is None:
        monkeypatch.delenv("DOT_GATE_URL")
    else:
        monkeypatch.setenv("DOT_GATE_URL", value)
    (tmp_path / "dot.credential").unlink()
    result = invoke("check", "--json", code=2)
    assert "Set DOT_GATE_URL" in result["error"]
    assert ":18802" in result["error"]
    factory.assert_not_called()


def test_reply_files(client, tmp_path):
    invoke, factory = client
    args = ("reply", "--id", "a", "--reply-file")
    for name in ("../dot.credential", "/tmp/x", "x..y", "a/b"):
        invoke(*args, name, code=2)
    folder = tmp_path / "replies"
    (folder / "link").symlink_to(tmp_path / "dot.credential")
    invoke(*args, "link", code=1)
    (folder / "big").write_bytes(b"x" * 65537)
    invoke(*args, "big", code=1)
    folder.rename(tmp_path / "old")
    folder.symlink_to(tmp_path / "old")
    invoke(*args, "big", code=1)
    factory.assert_not_called()


def test_usage(client):
    invoke, factory = client
    for flags in ((), ("--stdin", "--text", "secret"), ("--text", ""), ("--stdin",)):
        invoke("reply", "--id", "a", *flags, code=2)
    factory.assert_not_called()


def test_commands(client):
    invoke, factory = client
    invoke("--json", "check")
    result = invoke("pickup", "--bot=other")
    assert result["claims"] == [{"id": "a", "ok": True}, {"id": "b", "ok": True}]
    invoke("status", "--id", "c", "--json")
    invoke("claim", "--id", "d")
    assert [
        (c.args[1], json.loads(c.args[2]))
        for c in factory.return_value.request.call_args_list
    ] == [
        ("/dot/list", {}),
        ("/dot/list", {}),
        ("/dot/claim", {"id": "a"}),
        ("/dot/claim", {"id": "b"}),
        ("/dot/status", {"id": "c"}),
        ("/dot/claim", {"id": "d"}),
    ]


def test_errors(client, tmp_path):
    invoke, factory = client
    factory.return_value.getresponse.return_value.status = 401
    invoke("check", code=1)
    (tmp_path / "dot.credential").chmod(0o644)
    invoke("check", code=1)
    factory.assert_called_once()


def test_echoed_secret(client):
    invoke, factory = client
    factory.return_value.getresponse.return_value.read.return_value = json.dumps(
        {"ok": True, "result": TOKEN}
    ).encode()
    invoke("status", "--id", TOKEN, code=1)


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(TOKEN), ConnectionResetError(), b"bad json", b'{"ok":false}'],
)
def test_pickup_keeps_messages_and_continues_after_failure(client, failure):
    invoke, factory = client
    messages = [{"id": key, "text": "private-text"} for key in "abc"]
    factory.return_value.getresponse.return_value.read.side_effect = [
        json.dumps({"ok": True, "result": {"messages": messages}}).encode(),
        b'{"ok":true}',
        failure,
        b'{"ok":true}',
    ]
    result = invoke("pickup", code=1)
    assert result["result"]["messages"] == messages
    assert result["claims"] == [
        {"id": "a", "ok": True},
        {"id": "b", "ok": False, "error": "claim failed"},
        {"id": "c", "ok": True},
    ]


@pytest.mark.parametrize(
    "args, code",
    [
        (("reply", "--id", "a", "--text", "private-text"), 0),
        (("claim", "--id", "a"), 0),
        (("pickup",), 0),
        (("reply", "--id", "a"), 2),
    ],
)
def test_log_failure_preserves_result(client, tmp_path, args, code):
    invoke, _ = client
    expected = invoke(*args, code=code)
    log = tmp_path / "dot-inbox.log.jsonl"
    log.unlink()
    log.mkdir()
    assert invoke(*args, code=code, log_error=True) == {
        **expected,
        "log_error": "cannot write local log",
    }


def test_log_redacts_json_escaped_token(client, tmp_path):
    invoke, _ = client
    token = 'secret"with\\escapes'
    (tmp_path / "dot.credential").write_text(token)
    invoke("status", "--id", "prefix-" + json.dumps(token)[1:-1])
    assert (
        json.loads((tmp_path / "dot-inbox.log.jsonl").read_text())["id"] == "<redacted>"
    )
