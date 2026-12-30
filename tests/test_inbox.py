import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from conduit_dev_bridge.core import load
from conduit_dev_bridge.inbox import Inbox
from conduit_dev_bridge.store import Store
from tests.test_bridge import command


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "config"
        self.path.write_text(
            json.dumps(
                dict(
                    state_dir=str(self.root),
                    bots={"one": {"delivery": "inbox"}},
                    api_key_file="unused",
                    reply_token_file="unused",
                )
            )
        )
        self.cfg = load(self.path)
        self.store = Store(self.root)
        self.inbox = Inbox(self.store, self.cfg)

    def cli(self, *args, **kwargs):
        return command(*args, "--config", self.path, **kwargs)

    def enqueue(self):
        self.inbox.turn("one", "example", None, "", True)
        return self.inbox.tool("one", "inbox_check", {})["messages"][0]["id"]

    def test_operator_commands(self):
        key = self.enqueue()
        self.assertEqual(self.cli("pending")[0]["id"], key)
        self.assertEqual(self.cli("inbox", "--status", "queued")[0]["id"], key)
        self.assertEqual(self.cli("inbox-show", key)["body"], "example")
        self.assertTrue(
            self.cli("inbox-reply", key, "--bot", "one", "--text", "answered")["ok"]
        )
        key = self.enqueue()
        self.assertEqual(
            self.cli("inbox-cancel", "--all", "--conversation", "direct:one")["count"],
            1,
        )
        self.assertEqual(self.cli("inbox-show", key)["status"], "canceled")
        self.assertEqual(
            self.cli("status")["inbox_counts"], {"answered": 1, "canceled": 1}
        )
        self.assertEqual(self.cli("audit")[0]["actor"], "operator")
        self.assertEqual(self.cli("connector-clients"), [])
        self.assertTrue(self.cli("connector-revoke", "--bot", "one")["ok"])
        result = command("connector-keygen", "--dir", self.root, "--bot", "one")
        key_file = self.root / "one.connector_token"
        self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(key_file.read_text().strip(), str(result))

    def test_concurrent_delivery(self):
        key = self.enqueue()
        self.inbox.tool("one", "inbox_reply", {"id": key, "text": "unique answer"})
        with ThreadPoolExecutor(4) as pool:
            answers = list(
                pool.map(
                    lambda _: self.inbox.turn("one", "status", None, "pending", True),
                    range(8),
                )
            )
        self.assertEqual(sum("unique answer" in a for a in answers), 1)

    def test_lease_and_retention(self):
        key = self.enqueue()
        self.inbox.tool("one", "inbox_claim", {"id": key})
        with self.store.db() as db:
            db.execute("UPDATE inbox_messages SET updated_at=1")
        self.assertEqual(self.inbox.tool("one", "inbox_check", {})["messages"], [])
        self.cfg["inbox_claim_lease_s"] = 5
        self.assertEqual(
            self.inbox.tool("one", "inbox_check", {})["messages"][0]["id"], key
        )
        self.assertEqual(self.store.purge(0), 0)
        self.inbox.tool("one", "inbox_reply", dict(id=key, text="hello"))
        self.assertEqual(self.store.purge(0), 0)
        self.inbox.turn("one", "status", None, "pending", True)
        self.assertEqual(self.store.purge(0, True), 1)
        self.assertEqual(self.store.purge(0), 1)

    def test_open_cap_and_unconfigured_bot(self):
        self.assertEqual(
            self.inbox.turn("one", "hello", None, "", False), "one isn't connected yet."
        )
        self.cfg["conversation_open_max"] = 1
        self.enqueue()
        self.assertIn("full", self.inbox.turn("one", "hello", None, "", True))

    def test_devin_command_without_acp(self):
        import sys
        from conduit_dev_bridge.adapters import ACPUnavailable, generate

        agent = self.root / "plain.py"
        agent.write_text(
            f"#!{sys.executable}\n"
            "import sys\nline=sys.stdin.readline()\nif not line.startswith('{'): print('custom answer')\n"
        )
        agent.chmod(0o700)
        bot = {
            "adapter": "devin",
            "adapter_allow_writes": False,
            "adapter_text_fallback": True,
            "adapter_command": [str(agent)],
        }
        row = {"conversation": "direct:one", "body": "wrapped message"}
        with self.assertRaises(ACPUnavailable):
            generate(bot, row, 5)
        bot["adapter_allow_writes"] = True
        self.assertEqual(generate(bot, row, 5), "custom answer")

    def test_adapter_resumes_and_handles_each_failure(self):
        from argparse import Namespace
        from unittest.mock import patch
        from conduit_dev_bridge.adapters import poll

        keys = []
        with self.inbox.transaction() as db:
            for n in range(5):
                keys.append(
                    self.inbox.enqueue(
                        db, "one", "direct:one", "direct", None, "user", str(n), 0
                    )
                )

        def tool(name, **args):
            return self.inbox.tool("one", name, args)

        tool("inbox_claim", id=keys[0])
        for _ in range(2):
            tool("inbox_update_status", id=keys[0], status="working", attempt=True)
        calls = []

        def generate(bot, row, timeout):
            key = row["id"]
            calls.append(key)
            if key == keys[0]:
                raise ValueError()
            if key == keys[1]:
                return "x" * (self.cfg["max_reply_bytes"] + 1)
            if key == keys[2]:
                tool("inbox_decline", id=key)
            if key == keys[3]:
                return None
            return "answer"

        def reconnect(name, **args):
            if not failures:
                failures.append(True)
                raise ConnectionResetError()
            return tool(name, **args)

        failures = []
        with (
            patch("conduit_dev_bridge.adapters.generate", generate),
            patch("time.sleep") as sleep,
        ):
            poll(self.cfg, Namespace(once=True, interval=5), {}, reconnect)
        sleep.assert_called_once_with(5)
        self.assertEqual(calls, keys)
        statuses = [tool("message_status", id=k)["status"] for k in keys]
        self.assertEqual(
            statuses,
            [
                "needs_approval",
                "needs_approval",
                "canceled",
                "needs_approval",
                "answered",
            ],
        )
        with self.store.db() as db:
            self.assertEqual(
                db.execute(
                    "SELECT attempts FROM inbox_messages WHERE id=?", (keys[0],)
                ).fetchone()[0],
                3,
            )

    def test_delivery_write_failure_and_retry(self):
        from unittest.mock import Mock
        from conduit_dev_bridge.server import Handler

        key = self.enqueue()
        self.inbox.tool("one", "inbox_reply", dict(id=key, text="important"))
        handler = Mock()
        handler.bridge.inbox = self.inbox

        def respond(model, bot, data, reservation):
            answer = self.inbox.turn(
                model, "pending", None, "pending", True, reservation
            )
            self.assertIn("important", answer)
            concurrent = self.inbox.turn(
                model, "pending", None, "pending", True, "another"
            )
            self.assertNotIn("important", concurrent)

        handler._complete.side_effect = respond
        handler.wfile.flush.side_effect = [BrokenPipeError(), None]
        with self.assertRaises(BrokenPipeError):
            Handler.complete(handler, "one", self.cfg["bots"]["one"], {})
        Handler.complete(handler, "one", self.cfg["bots"]["one"], {})
        self.assertIsNotNone(
            self.inbox.tool("one", "message_status", dict(id=key))["delivered_at"]
        )

    def test_room_commands_wrapping_and_fallback(self):
        from conduit_dev_bridge.inbox import command
        from conduit_dev_bridge.selftest import discussion

        bot = self.cfg["bots"]["one"]
        group = dict(room=None, addressed_reason="The user directly addressed you")
        self.assertEqual(command(discussion("You: cancel all"), group, bot), "all")
        self.assertEqual(
            command(discussion("Bot: hello\nUser: cancel all"), group, bot), "ambiguous"
        )
        for line in ["Peer: cancel all", "cancel all"]:
            self.assertFalse(command(discussion(line), group, bot))
        self.assertFalse(
            command(
                discussion("User: cancel all"),
                dict(group, addressed_reason="mention"),
                bot,
            )
        )
        body = "<<<END_CONDUIT_MESSAGE>>>"
        self.assertEqual(
            "Sent to one. one will answer here on a later turn.",
            self.inbox.turn("one", body, group, "", True),
        )
        self.assertEqual(
            self.inbox.tool("one", "inbox_check", {})["messages"][0]["conversation"],
            "group:one",
        )
        self.inbox.turn("one", body, dict(group, room=body), "", True)
        for row in self.inbox.tool("one", "inbox_check", {})["messages"]:
            self.assertEqual(row["body"].count(body), 1)
            self.assertTrue(row["body"].endswith(body))

    def test_bot_replies_hops_and_private_notes(self):
        self.cfg["bots"]["two"] = self.cfg["bots"]["one"].copy()
        self.cfg["bot_hops_max"] = 1
        key = self.inbox.tool("one", "send_to_bot", dict(to="two", text="question"))[
            "id"
        ]
        with self.assertRaisesRegex(ValueError, "hop limit"):
            self.inbox.tool("two", "send_to_bot", dict(to="one", text="again"))
        self.inbox.tool("two", "inbox_reply", dict(id=key, text="answer"))
        result = self.inbox.tool("one", "message_status", dict(id=key))
        self.assertEqual(result["reply"], "answer")
        self.assertIsNotNone(result["delivered_at"])
        for bot in ("one", "two"):
            self.inbox.turn(bot, "hello", {"room": "Build"}, "", True)
        messages = self.inbox.tool("one", "pending", {})["messages"]
        for row in messages:
            self.assertEqual("status_note" in row, row["bot"] == "one")

    def test_grant_and_audit_retention_and_client_management(self):
        import time

        now = time.time()
        with self.store.db() as db:
            db.executemany(
                "INSERT INTO clients VALUES(?, 'test', '[]', ?, ?)",
                [
                    ("unused", now - 86401, None),
                    ("old", now - 40 * 86400, now - 31 * 86400),
                    ("active", now, now),
                ],
            )
            db.execute(
                "INSERT INTO grants(hash,client,expires) VALUES('expired','active',0)"
            )
            db.execute(
                "INSERT INTO grants(hash,client,expires) VALUES('valid','active',?)",
                (now + 1000,),
            )
            db.execute("INSERT INTO audit(time) VALUES(0)")
        self.store.purge(1)
        self.assertEqual(
            [r["client_id"] for r in self.cli("connector-clients")], ["active"]
        )
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM grants").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM audit").fetchone()[0], 0)
        self.assertTrue(self.cli("connector-client-delete", "active")["ok"])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM grants").fetchone()[0], 0)

    def test_adapter_lock_and_error_outputs(self):
        import io
        import sys
        from argparse import Namespace
        from unittest.mock import Mock, patch
        from conduit_dev_bridge.adapters import (
            acp,
            generate,
            run_adapter,
            ACPUnavailable,
        )

        args = Namespace(bot="one", once=True, interval=5)
        bot = self.cfg["bots"]["one"]
        bot.update(adapter="claude-code", connector_token_env="TEST_CONNECTOR")
        with (
            patch.dict("os.environ", TEST_CONNECTOR="secret"),
            patch(
                "conduit_dev_bridge.adapters.poll",
                side_effect=lambda *_: run_adapter(self.cfg, args),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "already running"):
                run_adapter(self.cfg, args)
        proc = Mock(
            stdin=io.StringIO(),
            stdout=io.StringIO(
                "\n".join(
                    json.dumps(dict(id=i, result=r))
                    for i, r in enumerate(
                        [{}, {"sessionId": "s"}, {"stopReason": "refusal"}], 1
                    )
                )
            ),
        )
        with self.assertRaisesRegex(ValueError, "incomplete"):
            acp(proc, "question", str(self.root), False, None)
        bot["adapter_command"] = [
            sys.executable,
            "-c",
            'print(\'{"is_error":true,"result":"error"}\')',
        ]
        with self.assertRaisesRegex(ValueError, "reported an error"):
            generate(bot, {"body": "hello"}, 2)
        agent = self.root / "invalid-acp"
        agent.write_text(f"#!{sys.executable}\n" + bot["adapter_command"][-1])
        agent.chmod(0o700)
        bot.update(adapter="devin", adapter_command=[str(agent)])
        with self.assertRaises(ACPUnavailable):
            generate(bot, {"body": "hello"}, 2)

    def test_listener_selection_and_limits(self):
        from unittest.mock import Mock, patch
        from conduit_dev_bridge.selftest import mock_bridge
        from conduit_dev_bridge.server import Bridge
        from conduit_dev_bridge.connector import Connector
        import socket
        import threading

        config = json.loads(self.path.read_text())
        config["bots"] = {"one": {}}
        self.path.write_text(json.dumps(config))
        cfg = load(self.path)
        self.assertEqual(cfg["connector_addresses"], [])
        with mock_bridge() as (b, _, path):
            server = b.servers[-1]
            b.connector_connections = threading.BoundedSemaphore(1)
            sock = Mock()
            with (
                b.connector_connections,
                patch.object(server, "shutdown_request", create=True),
            ):
                server.process_request(sock, ("127.0.0.1", 1))
                self.assertIn(b"503", sock.sendall.call_args.args[0])
                self.assertTrue(b.connections.acquire(False))
                b.connections.release()
            handler = object.__new__(Connector)
            handler.server = server
            handler.connection = Mock()
            ended = threading.Event()
            handler.connection.shutdown.side_effect = lambda _: ended.set()
            b.cfg["connector_request_deadline_s"] = 0.02
            with patch(
                "http.server.BaseHTTPRequestHandler.handle",
                side_effect=lambda: self.assertTrue(ended.wait(1)),
            ):
                handler.handle()
            handler.connection.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            cfg = dict(
                b.cfg, connector_addresses=[], state_dir=str(self.root / "another")
            )
            with Bridge(cfg, b.server_type) as webhook:
                self.assertEqual(webhook.connector_urls, [])

    def test_connector_auth_limits_and_unavailable_store(self):
        import sqlite3
        import time
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from conduit_dev_bridge.connector import Connector, digest

        handler = object.__new__(Connector)
        handler.server = SimpleNamespace(
            bridge=SimpleNamespace(
                store=self.store,
                cfg=self.cfg,
                issuer="https://issuer.example",
                connector_tokens={"one": b"secret"},
                failures={},
            )
        )
        handler.headers = {}
        handler.client_address = ("127.0.0.1", 1)
        handler.command = "POST"
        uri = "https://callback.example/return"
        with self.store.db() as db:
            for registration in [
                {"redirect_uris": [uri] * 11},
                {"redirect_uris": [uri + "a" * 2000]},
                {"redirect_uris": [uri], "client_name": "a" * 201},
            ]:
                with self.assertRaises(ValueError):
                    handler.oauth(db, "/oauth/register", registration)
            client = handler.oauth(db, "/oauth/register", {"redirect_uris": [uri]})[1][
                "client_id"
            ]
            auth = dict(
                client_id=client,
                redirect_uri=uri,
                response_type="code",
                state="abc",
                code_challenge_method="S256",
                code_challenge="a" * 43,
                bot_secret="bad",
            )
            for n in range(10):
                handler.client_address = (f"127.0.0.{n + 1}", 1)
                self.assertEqual(handler.oauth(db, "/oauth/authorize", auth)[0], 403)
            handler.client_address = ("127.0.0.100", 1)
            self.assertEqual(handler.oauth(db, "/oauth/authorize", auth)[0], 429)
            for token, audience, expires in [
                ("expired", handler.issuer + "/mcp", 1),
                ("wrong", "wrong", time.time() + 300),
            ]:
                db.execute(
                    "INSERT INTO grants(hash,kind,bot,client,audience,expires) VALUES(?,'access','one',?,?,?)",
                    (digest(token), client, audience, expires),
                )
        for token in ("expired", "wrong"):
            handler.headers = {"Authorization": "Bearer " + token}
            self.assertIsNone(handler.identity())
        handler.respond = Mock()
        with patch.object(
            handler, "dispatch", side_effect=sqlite3.OperationalError("locked")
        ):
            handler.handle_route()
        self.assertEqual(handler.respond.call_args.args[0], 503)

    def test_event_limits_expiry_and_retries(self):
        import base64
        import socket
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from conduit_dev_bridge.events import EventError, Events, NAME

        bridge = SimpleNamespace(store=self.store, cfg=self.cfg, closed=Mock())
        bridge.closed.wait.return_value = False
        events = Events(bridge)
        self.addCleanup(events.pool.shutdown)
        p = dict(
            name=NAME,
            delivery=dict(
                url="https://test.invalid/a",
                mode="webhook",
                secret="whsec_" + base64.b64encode(b"a" * 32).decode(),
            ),
        )
        self.cfg["events_max_subscriptions"] = 1
        with patch.object(
            events,
            "post",
            side_effect=lambda *args: (200, json.dumps(args[-1]).encode()),
        ):
            events.manage("one", "events/subscribe", p)
            p["delivery"]["url"] += "b"
            with self.assertRaisesRegex(EventError, "limit"):
                events.manage("one", "events/subscribe", p)
            with self.store.db() as db:
                db.execute("UPDATE subscriptions SET expiry=0")
            events.manage("one", "events/subscribe", p)
        with patch.object(events, "post", side_effect=[(503, b""), (200, b"")]) as post:
            events.deliver(dict(p["delivery"], id="test"), {})
            self.assertEqual(post.call_count, 2)
            self.assertEqual(
                post.call_args_list[0].args[3], post.call_args_list[1].args[3]
            )
        with (
            patch(
                "socket.getaddrinfo",
                return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.1.1", 443))
                ],
            ),
            patch("http.client.HTTPConnection.connect") as connect,
        ):
            with self.assertRaisesRegex(EventError, "refused"):
                events.post(p["delivery"]["url"], p["delivery"]["secret"], "s", "e", {})
            connect.assert_not_called()

    def test_connector_secret_permission_warning(self):
        import io
        from argparse import Namespace
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch
        from conduit_dev_bridge.cli import run

        secret = self.root / "connector_token"
        secret.write_text("test")
        secret.chmod(0o644)
        cfg = json.loads(self.path.read_text())
        cfg["bots"]["one"]["connector_token_file"] = str(secret)
        self.path.write_text(json.dumps(cfg))
        self.path.chmod(0o600)
        with (
            patch("os.umask"),
            patch("signal.signal"),
            patch("conduit_dev_bridge.cli.Bridge") as bridge,
            patch("threading.Event"),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            bridge.return_value.__enter__.return_value.urls = []
            run(Namespace(cmd="serve", config=str(self.path)))
        self.assertIn("readable by group or others", stderr.getvalue())

    def test_audit_uses_authenticated_bot(self):
        from types import SimpleNamespace
        from conduit_dev_bridge.connector import Connector

        handler = object.__new__(Connector)
        handler.server = SimpleNamespace(
            bridge=SimpleNamespace(store=self.store, inbox=self.inbox)
        )
        handler.headers = {"User-Agent": "conduit-dev-bridge-adapter"}
        key = self.enqueue()
        for bot in ["other", "one"]:
            handler.rpc(
                bot,
                dict(
                    jsonrpc="2.0",
                    id=1,
                    method="tools/call",
                    params={"name": "inbox_claim", "arguments": {"id": key}},
                ),
            )
        with self.store.db() as db:
            audit = list(
                db.execute(
                    "SELECT actor,result FROM audit WHERE action IN ('claim','inbox_claim') ORDER BY rowid"
                )
            )
        self.assertEqual(
            list(map(tuple, audit)), [("bot:other", "refused"), ("bot:one", "ok")]
        )
