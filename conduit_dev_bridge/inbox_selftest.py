"""Loopback acceptance scenarios for the 1.2 connector, using disposable secrets."""

import base64
import hashlib
import hmac
import json
import secrets
import sys
import threading
from argparse import Namespace
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request

from .adapters import run_adapter
from .selftest import call, chat, discussion
from .server import http


def scenarios(b, path):
    checks = {}
    token = secrets.token_urlsafe(32).encode()
    other = secrets.token_urlsafe(32).encode()
    endpoint = b.connector_urls[0]
    cfg = b.cfg
    cfg["connector_addresses"][0] = (None, b.servers[-1].server_address)
    cfg["bots"]["peer"].update(
        inbox_wait_direct_s=0,
        inbox_wait_group_s=0,
        delivery="inbox",
        handles=["peer"],
        display_name="Peer",
    )
    cfg["bots"]["second"] = dict(cfg["bots"]["peer"], display_name="Second")
    secret_file = path.parent / "peer.connector_token"
    secret_file.write_bytes(token)
    cfg["bots"]["peer"]["connector_token_file"] = str(secret_file)
    b.connector_tokens.update(peer=token, second=other)

    def send(text, stream=False):
        status, body = chat(b, text, stream, model="peer")
        assert status == 200
        return body if stream else body["choices"][0]["message"]["content"]

    def rpc(method, params=None, bearer=token):
        status, body = call(
            endpoint + "/mcp",
            bearer,
            dict(jsonrpc="2.0", id=1, method=method, params=params or {}),
        )
        assert status == 200
        return body

    def tool(name, bearer=token, **args):
        return rpc("tools/call", dict(name=name, arguments=args), bearer)["result"]

    def request(route, data=None, method=None, origin=None):
        req = Request(
            endpoint + route,
            None if data is None else json.dumps(data).encode(),
            {
                "Content-Type": "application/json",
                **({"Origin": origin} if origin else {}),
            },
            method=method,
        )
        try:
            response = http.open(req, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, response.read()

    checks["connector_routes"] = (
        request("/mcp", {})[0] == 401
        and "resource_metadata" in request("/mcp", {})[1]["WWW-Authenticate"]
        and request("/v1/chat/completions", {})[0] == 404
        and call(b.base + "/mcp", b.api, {})[0] == 404
    )
    checks["mcp_initialize"] = (
        rpc("initialize", {"protocolVersion": "2025-11-25"})["result"][
            "protocolVersion"
        ]
        == "2025-11-25"
        and len(rpc("tools/list")["result"]["tools"]) == 9
    )
    ack = send("private-inbox-body")
    key = tool("inbox_check")["structuredContent"]["messages"][0]["id"]
    checks["inbox_queue"] = "Sent to Peer" in ack and "Sent to Peer" in send(
        "another request", True
    )
    checks["inbox_isolation"] = all(
        tool(name, other, id=key, **args)["isError"]
        for name, args in [
            ("inbox_claim", {}),
            ("inbox_reply", {"text": "wrong"}),
            ("message_status", {}),
        ]
    )
    checks["inbox_pending"] = key in send("What's pending?")
    checks["inbox_reply"] = (
        not tool("inbox_reply", id=key, text="durable-answer")["isError"]
        and tool("inbox_reply", id=key, text="durable-answer")["structuredContent"][
            "duplicate"
        ]
        and tool("inbox_reply", id=key, text="conflict")["isError"]
    )
    with b.store.db() as db:
        db.execute("UPDATE inbox_messages SET answered_at=1 WHERE id=?", (key,))
    checks["inbox_delivery"] = "durable-answer" in send(
        "status"
    ) and "durable-answer" not in send("status")
    next_key = tool("inbox_check")["structuredContent"]["messages"][0]["id"]
    checks["inbox_cancel"] = (
        "Canceled" in send("cancel " + next_key)
        and tool("inbox_reply", id=next_key, text="late")["isError"]
    )
    room = lambda line: discussion(line).replace("You are @dev", "You are @peer")
    checks["room_optional"] = send(room("User: @peer hello")) == "(pass)"
    key = tool("inbox_check")["structuredContent"]["messages"][0]["id"]
    checks["room_pending"] = key in send(
        room("User: pending").replace(
            "Reply only when useful.", "The user directly addressed you."
        )
    )
    tool("inbox_reply", id=key, text="room-answer")
    checks["room_pass"] = (
        send(room("User: hello")) == "room-answer"
        and send(room("User: @peer ping")) == "(pass)"
    )
    checks["room_cancel"] = "Canceled" in send(
        room("User: cancel all").replace(
            "Reply only when useful.", "The user directly addressed you."
        )
    )
    cfg["bot_hops_max"] = 1
    forward = tool("send_to_bot", to="second", text="forward")["structuredContent"][
        "id"
    ]
    checks["hop_limit"] = tool(
        "send_to_bot", other, to="peer", text="again", conversation_of=forward
    )["isError"]
    cfg["bot_send_per_hour"] = 1
    checks["rate_limit"] = tool("send_to_bot", to="second", text="again")["isError"]

    uri = "http://127.0.0.1:1234/callback"
    client = json.loads(request("/oauth/register", {"redirect_uris": [uri]})[2])[
        "client_id"
    ]
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    auth = dict(
        client_id=client,
        redirect_uri=uri,
        response_type="code",
        code_challenge=challenge,
        code_challenge_method="S256",
        state="test",
    )
    route = "/oauth/authorize?" + urlencode(auth)
    status, headers, body = request(route, origin=endpoint)
    callback = urlsplit(uri)
    checks["oauth_form"] = (
        status == 200
        and b"Bot connector secret" in body
        and headers["Referrer-Policy"] == "same-origin"
        and f"form-action 'self' {callback.scheme}://{callback.netloc};"
        in headers["Content-Security-Policy"]
        and request(route, origin="null")[0] == 403
    )
    auth["bot_secret"] = token.decode()
    checks["redirect_mismatch"] = (
        request("/oauth/authorize", auth | {"redirect_uri": uri + "x"})[0] == 400
    )
    status, headers, _ = request("/oauth/authorize", auth, origin=endpoint)
    assert status == 302
    query = parse_qs(urlsplit(headers["Location"]).query)
    params = dict(
        grant_type="authorization_code",
        code=query["code"][0],
        client_id=client,
        redirect_uri=uri,
        code_verifier=verifier,
    )
    checks["pkce_failure"] = (
        request("/oauth/token", params | {"code_verifier": "z" * 64})[0] == 400
    )
    tokens = json.loads(request("/oauth/token", params)[2])
    checks["oauth_bearer"] = (
        query["state"] == ["test"]
        and "result" in rpc("ping", bearer=tokens["access_token"].encode())
        and request("/oauth/token", params)[0] == 400
    )
    refresh = dict(
        grant_type="refresh_token",
        client_id=client,
        refresh_token=tokens["refresh_token"],
    )
    rotated = json.loads(request("/oauth/token", refresh)[2])
    checks["oauth_rotation"] = (
        request("/oauth/token", refresh)[0] == 400
        and call(endpoint + "/mcp", rotated["access_token"].encode(), {})[0] == 401
        and request(
            "/oauth/token", refresh | {"refresh_token": rotated["refresh_token"]}
        )[0]
        == 400
    )

    received = threading.Event()
    webhook_key = secrets.token_bytes(32)

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            signed = (
                self.headers["webhook-id"]
                + "."
                + self.headers["webhook-timestamp"]
                + "."
            ).encode() + raw
            signature = (
                "v1,"
                + base64.b64encode(hmac.digest(webhook_key, signed, "sha256")).decode()
            )
            obj = json.loads(raw)
            valid = hmac.compare_digest(signature, self.headers["webhook-signature"])
            self.send_response(200 if valid else 403)
            self.end_headers()
            if "challenge" in obj:
                self.wfile.write(json.dumps({"challenge": obj["challenge"]}).encode())
            elif valid and "body" not in obj["data"] and obj["data"]["bot"] == "peer":
                received.set()

    with b.server_type(("127.0.0.1", 0), Receiver) as receiver:
        thread = threading.Thread(
            target=receiver.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()
        try:
            url = "http://127.0.0.1:" + str(receiver.server_address[1])
            sub = dict(
                name="inbox.message.created",
                arguments={},
                delivery=dict(
                    mode="webhook",
                    url=url,
                    secret="whsec_" + base64.b64encode(webhook_key).decode(),
                ),
            )
            cfg["events_allow_private"] = False
            checks["events_refusal"] = (
                rpc(
                    "events/subscribe",
                    sub
                    | {
                        "delivery": sub["delivery"]
                        | {"url": url.replace("http:", "https:")}
                    },
                )["error"]["code"]
                == -32015
            )
            cfg["events_allow_private"] = True
            sub_id = rpc("events/subscribe", sub)["result"]["id"]
            send("adapter question")
            checks["events_delivery"] = received.wait(3)
            rpc("events/unsubscribe", dict(id=sub_id))
        finally:
            receiver.shutdown()
            thread.join()
    args = Namespace(bot="peer", interval=5, once=True)
    script = path.parent / "agent.py"
    script.write_text("""import json,sys,os
assert os.environ["HOME"] == "/mock/home" and os.getcwd() != "/mock/home"
assert os.environ["PATH"] == "/mock/path"
assert "CONDUIT_BRIDGE_REPLY_TOKEN" not in os.environ
assert os.environ["XDG_CONFIG_HOME"] == "/mock/config"
assert os.environ["MOCK_AUTH"] == "mock" and "MOCK_PRIVATE" not in os.environ
assert sys.argv[1:]==['-p','--output-format','json','--permission-mode','plan','--restricted','--strict-mcp-config','--tools','','--no-session-persistence','--setting-sources','']
assert '<<<CONDUIT_MESSAGE>>>' in sys.stdin.read()
print(json.dumps({'result':'Claude mock answer'}))
""")
    cfg["bots"]["peer"].update(
        adapter="claude-code",
        adapter_env={"MOCK_AUTH": True, "CONDUIT_BRIDGE_REPLY_TOKEN": True},
        adapter_command=[sys.executable, str(script)],
    )
    with patch.dict(
        "os.environ",
        {
            "HOME": "/mock/home",
            "PATH": "/mock/path",
            "CONDUIT_BRIDGE_REPLY_TOKEN": "mock-bridge-secret",
            "XDG_CONFIG_HOME": "/mock/config",
            "MOCK_AUTH": "mock",
            "MOCK_PRIVATE": "private",
        },
    ):
        run_adapter(cfg, args)
    checks["claude_adapter"] = "Claude mock answer" in send("Devin question")
    script.write_text(
        f"#!{sys.executable}\n"
        + """import json,os,sys
from pathlib import Path
config = Path(os.environ["XDG_CONFIG_HOME"]) / "devin" / "config.json"
assert sys.argv[1:] == ["--config",str(config),"acp","--process-model","in-process"]
assert config.is_file()
def read(): return json.loads(sys.stdin.readline())
def write(obj): print(json.dumps(dict(jsonrpc='2.0',**obj)),flush=True)
for method,result in [('initialize',{}),('session/new',{'sessionId':'s'})]:
    msg=read()
    assert msg['method']==method
    write(dict(id=msg['id'],result=result))
msg=read()
assert msg['method']=='session/prompt'
write(dict(id=42,method='session/request_permission',params={'options':[{'kind':'allow_once','optionId':'yes'}]}))
assert read()['result']['outcome']['outcome']=='cancelled'
options = [{'kind':'allow_once','optionId':'yes'}, {'kind':'reject_once','optionId':'no'}]
write(dict(id=43,method='session/request_permission',params={'options':options}))
assert read()['result']['outcome']=={'outcome':'selected','optionId':'no'}
write(dict(method='session/update',params={'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'Devin mock answer'}}}))
write(dict(id=msg['id'],result={'stopReason':'end_turn'}))
"""
    )
    script.chmod(0o700)
    cfg["bots"]["peer"].update(adapter="devin", adapter_command=[str(script), "acp"])
    run_adapter(cfg, args)
    checks["devin_adapter"] = "Devin mock answer" in send("pending")
    with b.store.db() as db:
        audit = str([tuple(r) for r in db.execute("SELECT * FROM audit")])
    checks["audit_privacy"] = all(
        s not in audit for s in ("private-inbox-body", "durable-answer", token.decode())
    )
    return checks
