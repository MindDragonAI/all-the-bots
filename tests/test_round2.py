"""Regression cases for inbox delivery, connector limits and local adapters."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

from conduit_dev_bridge.adapters import codex_reply, codex_sandbox, generate, poll
from conduit_dev_bridge.connector import Connector, stdio
from conduit_dev_bridge.core import UsageError, load, url_for
from conduit_dev_bridge.events import EventError, Events
from conduit_dev_bridge.inbox import Inbox, audit
from conduit_dev_bridge.push import UNAVAILABLE, LatePush
from conduit_dev_bridge.selftest import chat, discussion, transport
from conduit_dev_bridge.server import Bridge
from conduit_dev_bridge.store import Store
from conduit_dev_bridge.transport import Transport
from tests.test_bridge import BIN, command

WORKSTREAMS = (
    "\n\nBot workstreams.\n"
    "Earlier tool and routing rules apply: quick things yourself, longer work to a workstream.\n"
    "Earlier coordination rules still apply.\n"
    "Your work (each line's age is how fresh it is):\n- none open"
)
NOTIFICATIONS = "\n\nConduit notifications: use native visible commentary ..."


class RoundTwo(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "config"
        for name in ("api", "reply", "connector", "push"):
            (self.root / name).write_text(name)
            (self.root / name).chmod(0o600)
        self.raw = dict(
            state_dir=str(self.root),
            listen=["127.0.0.1:0"],
            connector_listen=["127.0.0.1:0"],
            api_key_file=str(self.root / "api"),
            reply_token_file=str(self.root / "reply"),
            bots={
                "one": dict(
                    delivery="inbox",
                    inbox_wait_direct_s=0,
                    inbox_wait_group_s=0,
                    connector_token_file=str(self.root / "connector"),
                ),
                "two": dict(delivery="inbox"),
            },
        )
        self.cfg = self.config()
        self.store = Store(self.root)
        self.inbox = Inbox(self.store, self.cfg)
        self.bridge = SimpleNamespace(
            store=self.store,
            inbox=self.inbox,
            cfg=self.cfg,
            failures={},
            closed=threading.Event(),
        )
        self.args = SimpleNamespace(once=True, interval=5)

    def config(self, **changes):
        self.path.write_text(json.dumps(self.raw | changes))
        return load(self.path)

    def enqueue(self, bot="one", room=None):
        with self.inbox.transaction() as db:
            return self.inbox.enqueue(
                db,
                bot,
                "group:" + room if room else "direct:" + bot,
                "group" if room else "direct",
                room,
                "user",
                "question",
                0,
            )

    def tool(self, name, **args):
        return self.inbox.tool("one", name, args)

    def row(self, key):
        with self.store.db() as db:
            return dict(
                db.execute("SELECT * FROM inbox_messages WHERE id=?", (key,)).fetchone()
            )

    def test_stdio_busy_database(self):
        def lines():
            yield b"  \n"
            request = {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {"name": "inbox_check"},
            }
            with self.store.db() as db:
                db.execute("BEGIN EXCLUSIVE")
                yield json.dumps(dict(request, id=1)).encode()
            yield json.dumps(dict(request, id=2)).encode()
            with self.store.db() as db:
                db.execute("BEGIN EXCLUSIVE")
                yield json.dumps(dict(request, id=3)).encode()
            yield json.dumps(dict(request, id=4)).encode()

        connect = sqlite3.connect
        with (
            patch("sqlite3.connect", lambda path, timeout: connect(path, timeout=0.01)),
            patch("sys.stdin", SimpleNamespace(buffer=lines())),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            stdio(self.cfg, "one")
        responses = list(map(json.loads, out.getvalue().splitlines()))
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4])
        for r in responses[::2]:
            self.assertEqual(
                r["error"], {"code": -32000, "message": "temporarily unavailable"}
            )
        for r in responses[1::2]:
            self.assertFalse(r["result"]["isError"])

    def test_startup_reservations(self):
        live, dead, legacy = [self.enqueue() for _ in range(3)]
        self.tool("inbox_reply", id=live, text="answer")
        self.inbox.marker("one", live, "held")
        self.assertEqual(self.row(live)["reservation_pid"], os.getpid())
        with self.store.db() as db:
            db.execute(
                "UPDATE inbox_messages SET reservation='old' WHERE id IN (?,?)",
                (dead, legacy),
            )
            db.execute(
                "UPDATE inbox_messages SET reservation_pid=? WHERE id=?", (2**30, dead)
            )
        with transport() as (server, _), Bridge(self.cfg, server):
            self.assertEqual(self.row(live)["reservation"], "held")
            for key in (dead, legacy):
                self.assertIsNone(self.row(key)["reservation"])
                self.assertIsNone(self.row(key)["reservation_pid"])
        self.inbox.finish_delivery("held", True)
        self.assertIsNone(self.row(live)["reservation_pid"])

    def test_event_addresses(self):
        events = Events(self.bridge)
        self.addCleanup(events.shutdown)
        events.transport.resolve = Mock()
        events.transport.request = Mock()

        def post(scheme, *ips):
            events.transport.resolve.return_value = [
                (None, None, None, "", (ip, 80)) for ip in ips
            ]
            events.post(scheme + "://receiver.lan", "whsec_" + "a" * 32, "s", "e", {})

        self.assertTrue(self.cfg["events_allow_private"])
        for scheme in ("http", "https"):
            post(
                scheme,
                "127.0.0.1",
                "::1",
                "10.1.1.1",
                "172.16.0.1",
                "192.168.1.1",
                "100.64.0.1",
                "fc00::1",
                "::ffff:10.1.2.3",
            )
            self.assertEqual(
                events.transport.request.call_args.args[1], ("127.0.0.1", 80)
            )
        post("https", "8.8.8.8")
        events.transport.request.reset_mock()
        for ip in (
            "169.254.1.1",
            "fe80::1",
            "224.1.2.3",
            "ff02::1",
            "0.0.0.0",
            "::",
            "192.0.2.1",
        ):
            with self.assertRaises(EventError):
                post("https", ip)
        with self.assertRaises(EventError):
            post("https", "8.8.8.8", "10.1.1.1")
        with self.assertRaises(EventError):
            post("http", "8.8.8.8")
        self.cfg["events_allow_private"] = False
        for ip in ("127.0.0.1", "10.1.1.1"):
            with self.assertRaises(EventError):
                post("https", ip)
        events.transport.request.assert_not_called()
        with self.assertRaises(UsageError):
            self.config(events_allow_private=1)

    def test_capacity_drop(self):
        events = Events(self.bridge)
        self.addCleanup(events.shutdown)
        key = self.enqueue()
        with self.store.db() as db:
            db.execute(
                "INSERT INTO subscriptions VALUES('s','one','unused','unused',?,1)",
                (time.time() + 30,),
            )
        events.capacity = Mock()
        events.capacity.acquire.return_value = False
        with patch.object(events.pool, "submit") as submit:
            events.notify(key)
            submit.assert_not_called()
        events.capacity.acquire.assert_called_once_with(blocking=False)
        self.assertEqual(self.row(key)["status"], "queued")
        with self.store.db() as db:
            self.assertEqual(
                db.execute(
                    "SELECT message_id FROM audit WHERE result='dropped'"
                ).fetchone()[0],
                key,
            )

    def test_deadline_and_shutdown_interrupt_reads(self):
        for shutdown in (True, False):
            net = Transport()
            sock = Mock()
            net.socket_factory = Mock(return_value=sock)
            reading = threading.Event()
            done = threading.Event()
            sock.shutdown.side_effect = lambda *_: done.set()

            def read(*_):
                reading.set()
                if not done.wait(2):
                    raise AssertionError("read was not interrupted")
                return b""

            with patch("http.client.HTTPConnection") as conn:
                conn.return_value.getresponse.return_value.__enter__.return_value.read.side_effect = read

                def run():
                    with self.assertRaises(TimeoutError):
                        net.request(
                            urlsplit("http://127.0.0.1"),
                            ("127.0.0.1", 80),
                            "POST",
                            "/",
                            b"",
                            {},
                            time.monotonic() + (10 if shutdown else 0.1),
                            10,
                        )

                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(run)
                    self.assertTrue(reading.wait(1))
                    if shutdown:
                        net.close()
                    future.result(1)
            sock.close.assert_called()

    def test_refusal_and_audit_expiry(self):
        with self.store.db() as db:
            db.execute("INSERT INTO audit(time) VALUES(0)")
            for _ in range(300):
                audit(
                    db, "anonymous", "authenticate", None, None, None, None, "refused"
                )
        self.store.expire_connector_state()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM audit").fetchone()[0], 1)

    def handler(self):
        handler = object.__new__(Connector)
        handler.server = SimpleNamespace(bridge=self.bridge)
        handler.headers = {}
        handler.client_address = ("127.0.0.1", 0)
        return handler

    def test_registration_flood(self):
        h = self.handler()
        self.cfg["connector_max_clients"] = 3
        with self.store.db() as db:

            def register():
                return h.oauth(
                    db,
                    "/oauth/register",
                    {"redirect_uris": ["http://127.0.0.1/callback"]},
                )

            protected = register()[1]["client_id"]
            db.execute("UPDATE clients SET last_used=?", (time.time(),))
            oldest = register()[1]["client_id"]
            for _ in range(8):
                self.assertEqual(register()[0], 201)
            self.assertEqual(register()[0], 429)
            h.client_address = ("127.0.0.2", 0)
            self.assertEqual(register()[0], 201)
            ids = [r[0] for r in db.execute("SELECT id FROM clients")]
            self.assertIn(protected, ids)
            self.assertNotIn(oldest, ids)
            self.assertEqual(len(ids), 3)
            db.execute("UPDATE clients SET last_used=?", (time.time(),))
            self.assertEqual(register()[0], 429)

    def test_parent_cannot_reset_hops(self):
        parent = self.enqueue()
        self.inbox.tool("two", "send_to_bot", dict(to="one", text="first"))
        self.cfg["bot_hops_max"] = 1
        with self.assertRaisesRegex(UsageError, "hop limit"):
            self.tool("send_to_bot", to="two", text="again", conversation_of=parent)

    def test_connector_failure_limits(self):
        for code, once, count in [(None, True, 3), (401, True, 1), (403, False, 1)]:
            error = (
                HTTPError("", code, "", {}, None) if code else ConnectionRefusedError()
            )
            tool = Mock(side_effect=error)
            self.args.once = once
            with (
                patch("time.sleep"),
                redirect_stderr(io.StringIO()) as log,
                self.assertRaises(UsageError),
            ):
                poll(self.cfg, self.args, {}, tool)
            self.assertIn("connector", log.getvalue())
            self.assertEqual(tool.call_count, count)

    def test_retry_post_across_restart(self):
        key = self.enqueue()
        seen = []

        def tool(name, **args):
            if name == "inbox_reply":
                seen.append(args)
                if len(seen) <= 3:
                    raise ConnectionResetError()
            return self.tool(name, **args)

        bot = {"_outbox": self.root / "pending.reply"}
        with (
            patch("time.sleep") as sleep,
            patch(
                "conduit_dev_bridge.adapters.generate", return_value="finished"
            ) as gen,
        ):
            with self.assertRaises(UsageError):
                poll(self.cfg, self.args, bot, tool)
            self.assertEqual(sleep.call_args_list, [call(5), call(10)])
            self.assertEqual(self.row(key)["status"], "working")
            poll(self.cfg, self.args, bot, tool)
            gen.assert_called_once()
        self.assertEqual(self.row(key)["reply"], "finished")
        self.assertEqual(len({r["reply_key"] for r in seen}), 1)
        self.assertFalse(bot["_outbox"].exists())

    def test_adapter_sign_in_note(self):
        for adapter, stream in (("command", "stderr"), ("devin", "stdout")):
            key = self.enqueue()
            script = (
                f"import sys; print('Please log in PRIVATE' + 'x'*100000, "
                f"file=sys.{stream}); sys.exit(1)"
            )
            agent = self.root / "agent"
            agent.write_text(f"#!{sys.executable}\n{script}")
            agent.chmod(0o700)
            bot = {
                "adapter": adapter,
                "adapter_command": [str(agent)],
                "adapter_allow_writes": False,
            }
            logs = io.StringIO()
            with patch("time.sleep"), redirect_stderr(logs):
                poll(self.cfg, self.args, bot, self.tool)
            self.assertEqual(logs.getvalue(), "")
            self.assertEqual(self.row(key)["status"], "needs_approval")
            self.assertEqual(
                self.row(key)["status_note"],
                "adapter sign-in required or expired; sign in again as the service user (attempt 3/3)",
            )

    def test_timeouts_status_retry(self):
        key = self.enqueue()
        with (
            patch("time.sleep") as sleep,
            patch(
                "conduit_dev_bridge.adapters.generate",
                side_effect=[OSError(), ValueError(), TimeoutError()],
            ),
        ):
            poll(self.cfg, self.args, {}, self.tool)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(self.row(key)["status"], "needs_approval")
        self.assertIn(
            "adapter timeout", self.inbox.turn("one", "pending", None, "pending", True)
        )
        command("inbox-retry", key, "--config", self.path)
        self.assertEqual(self.row(key)["attempts"], 0)
        self.assertEqual(self.row(key)["status"], "queued")
        with patch("conduit_dev_bridge.adapters.generate", return_value="ok"):
            poll(self.cfg, self.args, {}, self.tool)
        self.assertEqual(self.row(key)["reply"], "ok")
        command("inbox-retry", key, "--config", self.path, expected=1)

    def test_finish_failure_reconciled_without_second_response(self):
        key = self.tool("send_to_bot", to="two", text="question")["id"]
        self.inbox.tool("two", "inbox_reply", dict(id=key, text="answer"))
        h = self.handler()
        h.wfile = io.BytesIO()
        h.respond = Mock()

        def dispatch():
            h.rpc(
                "one",
                dict(
                    jsonrpc="2.0",
                    id=1,
                    method="tools/call",
                    params=dict(name="message_status", arguments=dict(id=key)),
                ),
            )
            h.respond(200)

        h.dispatch = dispatch
        with patch.object(
            self.inbox,
            "finish_delivery",
            side_effect=sqlite3.OperationalError("locked"),
        ) as finish:
            h.handle_route()
            self.assertEqual(finish.call_count, 3)
        h.respond.assert_called_once_with(200)
        self.assertIsNotNone(self.row(key)["reservation"])
        self.inbox.reconcile()
        self.assertIsNotNone(self.row(key)["delivered_at"])
        with self.store.db() as db:
            self.assertEqual(
                db.execute("SELECT actor FROM audit WHERE action='deliver'").fetchone()[
                    0
                ],
                "bot:one",
            )

    def test_config_and_devin(self):
        self.assertEqual(
            self.config(connector_public_url="https://EXAMPLE.lan:443/")[
                "connector_public_url"
            ],
            "https://example.lan",
        )
        for value in ("https://example.lan/path", "https://example.lan?q"):
            with self.assertRaises(UsageError):
                self.config(connector_public_url=value)
        with self.assertRaises(UsageError):
            self.config(adapter_timeout_s=29)
        self.assertEqual(self.config(adapter_timeout_s=7200)["adapter_timeout_s"], 7200)
        bot = self.raw["bots"]["one"]
        bot.update(adapter="devin", adapter_command=["/mock/devin"])
        commands = [["env", "devin", "acp"], ["python", "wrapper.py"], ["devin", "-c", "x"]]
        for flag in ("--cloud", "--config", "--agent-type", "--permission-mode"):
            commands.extend([["devin", "acp", flag, "value"], ["devin", flag + "=value"]])
        for command in commands:
            with self.subTest(command=command):
                bot.update(adapter_command=command, adapter_allow_writes=False)
                with self.assertRaisesRegex(UsageError, "Devin default mode requires"):
                    self.config()
                with self.assertRaisesRegex(UsageError, "Devin default mode requires"):
                    generate(bot, {"body": "q"}, 30)
                bot["adapter_allow_writes"] = True
                self.config()
        bot.update(adapter_command=["/mock/devin"], adapter_allow_writes=False)
        from conduit_dev_bridge.adapters import invoke

        script = "import os; print(os.getenv('XDG_DATA_HOME', 'unset'))"

        def data_home(**options):
            self.raw["bots"]["one"] = bot | options
            return invoke(
                [sys.executable, "-c", script],
                self.config()["bots"]["one"],
                "",
                str(self.root),
                3,
                "text",
            )

        with patch.dict(os.environ, XDG_DATA_HOME="/normal"):
            self.assertEqual(data_home(), "/normal")
            self.assertEqual(data_home(adapter_inherit_data_home=True), "/normal")
            self.assertEqual(
                Path(data_home(adapter_isolate_data_home=True)).parent, self.root
            )
            self.assertEqual(
                Path(data_home(adapter_inherit_data_home=False)).parent, self.root
            )
            del os.environ["XDG_DATA_HOME"]
            self.assertEqual(data_home(), "unset")
            with self.assertRaises(UsageError):
                data_home(adapter_isolate_data_home="yes")
        with self.assertRaises(TimeoutError):
            invoke(
                [sys.executable, "-c", "import time;time.sleep(3)"],
                bot,
                "",
                str(self.root),
                0.1,
                "text",
            )

    def test_devin_private_config(self):
        bot = {"adapter": "devin", "adapter_command": ["/mock/devin"]}
        with (
            patch.dict(
                os.environ,
                HOME="/user",
                DEVIN_MODE="custom",
                XDG_CACHE_HOME="/user/cache",
                XDG_CONFIG_HOME="/user/config",
                XDG_DATA_HOME="/user/data",
            ),
            patch("conduit_dev_bridge.adapters.run_child") as child,
        ):

            def inspect(argv, bot, prompt, scratch, timeout, adapter, env, stderr):
                home = Path(env["XDG_CONFIG_HOME"])
                config = home / "devin" / "config.json"
                self.assertEqual(home.parent, Path(scratch))
                self.assertEqual(
                    argv,
                    [
                        "/mock/devin",
                        "--config",
                        str(config),
                        "acp",
                        "--process-model",
                        "in-process",
                    ],
                )
                self.assertNotIn("DEVIN_MODE", env)
                self.assertNotIn("XDG_CACHE_HOME", env)
                self.assertEqual(env["HOME"], "/user")
                self.assertEqual(env["XDG_DATA_HOME"], "/user/data")
                self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                self.assertEqual(config.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
                policy = json.loads(config.read_text())
                self.assertEqual(policy["hooks"], {})
                self.assertFalse(policy["subagents_enabled"])
                self.assertFalse(any(policy["read_config_from"].values()))
                self.assertTrue(
                    {"read", "exec", "edit", "write", "mcp__*", "fetch", "web_search"}
                    <= set(policy["permissions"]["deny"])
                )
                return home

            child.side_effect = inspect
            bot["adapter_env"] = {"DEVIN_MODE": True, "XDG_CACHE_HOME": True}
            for command in (["/mock/devin"], ["/mock/devin", "acp"]):
                bot["adapter_command"] = command
                home = generate(bot, {"body": "q"}, 30)
                self.assertFalse(home.exists())
            bot.update(adapter_allow_writes=True)
            child.side_effect = None
            generate(bot, {"body": "q"}, 30)
            self.assertEqual(
                child.call_args.args[0],
                ["/mock/devin", "acp", "--process-model", "in-process"],
            )
            env = child.call_args.args[6]
            self.assertEqual(env["XDG_CONFIG_HOME"], "/user/config")
            self.assertEqual(env["DEVIN_MODE"], "custom")
            self.assertEqual(env["XDG_CACHE_HOME"], "/user/cache")

    def test_ignore_groups(self):
        for value in (1, "true", None):
            with self.assertRaisesRegex(UsageError, "ignore_groups"):
                self.config(bots={"one": dict(delivery="inbox", ignore_groups=value)})
        prompt = discussion("User: @one hello").replace("@dev", "@one")
        with transport() as (server, _), Bridge(self.cfg, server) as bridge:

            def send(line):
                return chat(bridge, line, model="one")[1]["choices"][0]["message"][
                    "content"
                ]

            self.assertEqual("(pass)", send(prompt))
            key = self.tool("inbox_check")["messages"][0]["id"]
            self.tool("inbox_reply", id=key, text="old room answer")
            bot = bridge.cfg["bots"]["one"]
            bot["ignore_groups"] = True
            bot["late_push"]["enabled"] = True
            for line in (
                prompt,
                discussion("User: hello"),
                discussion("User: @one cancel all"),
                discussion("User: @one [conduit-bridge-delivery m_example]"),
            ):
                self.assertEqual(send(line), "(pass)")
            self.assertEqual(self.tool("inbox_check")["messages"], [])
            self.assertIsNone(LatePush(self.bridge).claim("one"))
            self.assertEqual(send(f"[conduit-bridge-delivery {key}]"), UNAVAILABLE)
            self.assertIsNone(self.row(key)["delivered_at"])
            self.assertIn("Sent to one", send("direct question"))
            self.assertIn(
                "direct question", self.tool("inbox_check")["messages"][0]["body"]
            )

    def test_ignore_groups_hides_existing_rows(self):
        old = self.enqueue(room="Build")
        claimed = self.enqueue(room="Build")
        self.tool("inbox_claim", id=claimed)
        sent = self.tool("send_to_bot", to="two", text="forward", conversation_of=old)[
            "id"
        ]
        direct = self.enqueue()
        self.cfg["bots"]["one"]["ignore_groups"] = True
        for options in (
            {"limit": 1},
            {"include_claimed": True},
            {"actionable_only": True},
        ):
            messages = self.tool("inbox_check", **options)["messages"]
            self.assertEqual([m["id"] for m in messages], [direct])
        self.assertEqual([m["id"] for m in self.tool("pending")["messages"]], [direct])
        for name, args in [
            ("inbox_claim", {"id": old}),
            ("inbox_reply", {"id": claimed, "text": "hidden"}),
            ("message_status", {"id": old}),
            ("message_status", {"id": sent}),
            ("send_to_bot", {"to": "two", "text": "hidden", "conversation_of": old}),
        ]:
            with self.assertRaisesRegex(UsageError, "unknown message"):
                self.tool(name, **args)
        self.assertEqual(self.row(old)["status"], "queued")
        self.assertEqual(self.row(claimed)["status"], "picked_up")
        self.tool("inbox_claim", id=direct)
        self.tool("inbox_reply", id=direct, text="ok")
        self.assertEqual(self.tool("message_status", id=direct)["status"], "answered")

    def test_ignored_room_cannot_be_forwarded_or_delivered_via_peer(self):
        old = self.enqueue(room="Build")
        self.tool("inbox_reply", id=old, text="old answer")
        self.cfg["bots"]["one"]["ignore_groups"] = True
        peer = self.enqueue("two", room="Build")
        with self.assertRaisesRegex(UsageError, "ignores groups"):
            self.inbox.tool(
                "two", "send_to_bot", dict(to="one", text="hello", conversation_of=peer)
            )
        answer = self.inbox.turn("two", "hello", {"room": "Build"}, "", True)
        self.assertNotIn("old answer", answer)
        self.assertIsNone(self.row(old)["delivered_at"])

    def test_room_command_and_marker_scope(self):
        key = self.enqueue(room="Build")
        with transport() as (server, _), Bridge(self.cfg, server) as bridge:

            def send(line, bot="one"):
                return chat(bridge, line, model=bot)[1]["choices"][0]["message"][
                    "content"
                ]

            line = discussion(
                "Peer: hi\nUser: @one cancel all", "The user directly addressed you."
            ).replace("@dev", "@one")
            self.assertIn("resend", send(line))
            self.assertEqual(self.row(key)["status"], "queued")
            self.tool("inbox_reply", id=key, text="private")
            marker = f"[conduit-bridge-delivery {key}]"
            self.assertEqual(send(marker, "two"), UNAVAILABLE)
            bridge.cfg["bots"]["one"]["late_push"]["enabled"] = True
            self.assertEqual(send("[conduit-bridge-delivery m_unknown]"), UNAVAILABLE)
            self.assertEqual(send(marker), UNAVAILABLE)
            canceled = self.enqueue()
            self.tool("inbox_decline", id=canceled)
            self.assertEqual(send(f"[conduit-bridge-delivery {canceled}]"), UNAVAILABLE)
            with self.store.db() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM inbox_messages").fetchone()[0], 2
                )

    def test_inbox_conduit_context(self):
        with transport() as (server, _), Bridge(self.cfg, server) as bridge:

            def send(line, bot="one"):
                return chat(bridge, line, model=bot)[1]["choices"][0]["message"][
                    "content"
                ]

            for suffix in (WORKSTREAMS, NOTIFICATIONS):
                key = self.enqueue()
                self.tool("inbox_reply", id=key, text="private")
                marker = f"[conduit-bridge-delivery {key}]"
                bridge.cfg["bots"]["one"]["late_push"]["enabled"] = False
                self.assertEqual(send(marker + suffix), UNAVAILABLE)
                for bot in ("one", "two"):
                    bridge.cfg["bots"][bot]["late_push"]["enabled"] = True
                self.assertEqual(send(marker + suffix, "two"), UNAVAILABLE)
                for invalid in (
                    "[conduit-bridge-delivery m_unknown]" + suffix,
                    marker + " trailing" + suffix,
                    "prefix " + marker + suffix,
                    "prefix" + suffix + marker,
                    marker + "\n" + suffix,
                    marker + suffix + marker,
                    marker + "\n\nUnknown heading",
                    marker + suffix + "x" * 16384,
                ):
                    self.assertEqual(send(invalid), UNAVAILABLE)
                self.assertIn("private", send(marker + suffix))
                self.assertEqual(send(marker + suffix), UNAVAILABLE)

            context = (
                "\n\nDirection order: current user instructions supersede ..."
                + WORKSTREAMS
                + NOTIFICATIONS
            )
            for body, suffix in (
                ("Code word lantern-84. How many hours are in a day?", context),
                ("oak-33\nBot workstreams. Keep this line.", NOTIFICATIONS),
            ):
                answer = send(body + suffix)
                self.assertEqual(answer, "Sent to one. The reply will show up here.")
                key = self.tool("inbox_check")["messages"][0]["id"]
                self.assertEqual(self.row(key)["body"], body)
                self.assertIn(f"queued). ({key})", send("what's pending?" + context))
                self.assertIn(
                    "Canceled the message to one.", send("cancel " + key + suffix)
                )
            self.assertEqual(send(context), "How can I help?")

    def test_push_unconfirmed_and_busy_recording(self):
        push = LatePush(self.bridge)
        key = self.enqueue()
        self.tool("inbox_reply", id=key, text="private")

        def unavailable(options, message):
            self.assertEqual(self.inbox.marker("two", message, "foreign"), UNAVAILABLE)

        with (
            patch.object(push, "send", side_effect=unavailable) as send,
            patch("conduit_dev_bridge.push.DELIVERY_TIMEOUT", 0),
            patch.object(self.bridge.closed, "wait", return_value=True),
            redirect_stderr(io.StringIO()) as log,
        ):
            push.run("one", {})
        send.assert_called_once_with({}, key)
        self.assertIn("delivery unconfirmed", log.getvalue())
        self.assertEqual(self.row(key)["push_state"], "push_failed")
        self.assertIsNone(self.row(key)["delivered_at"])
        self.assertIsNone(push.claim("one"))
        with self.store.db() as db:
            db.execute("UPDATE inbox_messages SET push_after=0")

        def deliver(options, message):
            self.inbox.marker("one", message, "test")
            self.inbox.settle("test", True)

        with (
            patch.object(push, "send", side_effect=deliver) as send,
            patch.object(
                push,
                "confirmed",
                side_effect=[sqlite3.OperationalError("busy"), unittest.mock.DEFAULT],
                wraps=push.confirmed,
            ),
            patch.object(self.bridge.closed, "wait", side_effect=[False, True]),
        ):
            push.run("one", {})
        send.assert_called_once_with({}, key)
        self.assertEqual(self.row(key)["push_state"], "pushed")

    def test_push_api_and_fallback_race(self):
        requests = []
        received = threading.Event()

        class Hermes(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                data = (
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if self.command == "POST"
                    else None
                )
                requests.append((self.path, self.headers.get("Authorization"), data))
                if data is None:
                    body = {
                        "object": "list",
                        "data": [],
                        "limit": 200,
                        "offset": 0,
                        "has_more": False,
                    }
                elif self.path.endswith("/chat"):
                    body = {
                        "object": "hermes.session.chat.completion",
                        "session_id": "abc",
                        "status": "completed",
                        "message": {"role": "assistant", "content": "ok"},
                        "usage": {},
                        "runtime": {},
                    }
                else:
                    body = {
                        "object": "hermes.session",
                        "session": {"id": "abc", "title": "Bot Chat"},
                    }
                self.send_response(201 if body["object"] == "hermes.session" else 200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
                if self.path.endswith("/chat"):
                    received.set()

            do_POST = do_GET

        with transport() as (server, _), server(("127.0.0.1", 0), Hermes) as api:
            thread = threading.Thread(
                target=api.serve_forever, args=(0.05,), daemon=True
            )
            thread.start()
            try:
                opts = dict(
                    enabled=True,
                    url=url_for(api.server_address),
                    profile="one",
                    key_file=str(self.root / "push"),
                )
                self.raw["bots"]["one"]["late_push"] = opts
                key = self.enqueue()
                self.tool("inbox_reply", id=key, text="untrusted content")
                with Bridge(self.config(), server) as bridge:
                    self.assertTrue(received.wait(3))
                    marker = f"[conduit-bridge-delivery {key}]"
                    base = "/p/one/api/sessions"
                    self.assertEqual(
                        requests,
                        [
                            (
                                base + "?limit=200&title=Bot%20Chat&include_hidden=1",
                                "Bearer push",
                                None,
                            ),
                            (base, "Bearer push", {"title": "Bot Chat"}),
                            (base + "/abc/chat", "Bearer push", {"message": marker}),
                        ],
                    )
                    self.assertIsNone(self.row(key)["delivered_at"])
                    self.assertIn(
                        "untrusted content",
                        chat(bridge, "pending", model="one")[1]["choices"][0][
                            "message"
                        ]["content"],
                    )
                    self.assertEqual(
                        chat(bridge, marker, model="one")[1]["choices"][0]["message"][
                            "content"
                        ],
                        UNAVAILABLE,
                    )
                self.assertEqual(self.row(key)["push_state"], "pushed")
                self.assertEqual(self.row(key)["push_attempts"], 1)
            finally:
                api.shutdown()
                thread.join()

    def test_push_hidden_conflict_and_queued(self):
        push = LatePush(self.bridge)
        opts = {"url": "http://127.0.0.1:1234", "key_file": str(self.root / "push")}
        base = "/api/sessions"
        query = base + "?limit=200&title=Bot%20Chat&include_hidden=1"
        hidden = {"title": " Bot Chat ", "id": "local-abc_1", "hidden": True}
        queued = {
            "object": "hermes.session.chat.queued",
            "session_id": hidden["id"],
            "status": "queued",
            "delivery_id": "d1",
        }
        for field, conflict in (
            ("sessions", None),
            ("data", None),
            ("data", 400),
            ("data", 409),
        ):
            key = self.enqueue()
            self.tool("inbox_reply", id=key, text="waiting")
            responses = []
            paths = []
            if conflict:
                responses.extend(
                    [
                        (200, b'{"data":[]}'),
                        (conflict, b'{"error":{"code":"invalid_title"}}'),
                    ]
                )
                paths.extend([query, base])
            responses.extend(
                [
                    (
                        200,
                        json.dumps(
                            {field: [None, {"title": "Bot Chat 2"}, hidden]}
                        ).encode(),
                    ),
                    (202, json.dumps(queued).encode()),
                ]
            )
            paths.extend([query, base + "/local-abc_1/chat"])

            def finish_turn(timeout, key=key):
                if self.row(key)["delivered_at"] is not None:
                    return True
                self.assertNotEqual(self.row(key)["push_state"], "pushed")
                self.assertIsNone(push.claim("one"))
                self.assertIn("waiting", self.inbox.marker("one", key, "queued"))
                self.inbox.settle("queued", True)
                return False

            with (
                patch.object(
                    push.transport, "request", side_effect=responses
                ) as request,
                patch.object(self.bridge.closed, "wait", side_effect=finish_turn),
            ):
                push.run("one", opts)
            self.assertEqual([c.args[3] for c in request.call_args_list], paths)
            self.assertEqual(self.row(key)["push_state"], "pushed")
            self.assertEqual(self.row(key)["push_attempts"], 1)

    def test_failed_push_budget_and_fallback(self):
        opts = dict(
            enabled=True, url="http://127.0.0.1:1234", key_file=str(self.root / "push")
        )
        for url in (
            "http://192.0.2.1",
            "http://localhost.example",
            "http://127.0.0.1/path",
        ):
            with self.assertRaises(UsageError):
                self.config(late_push=opts | dict(url=url))
        self.assertTrue(
            self.config(late_push=opts)["bots"]["one"]["late_push"]["enabled"]
        )
        key = self.enqueue()
        self.tool("inbox_reply", id=key, text="waiting")
        push = LatePush(self.bridge)
        with patch.object(
            push.transport,
            "request",
            side_effect=[(200, b'[{"title":"Bot Chat","id":"abc"}]'), (403, b"")],
        ) as request:
            self.assertEqual(push.claim("one"), key)
            with self.assertRaises(ValueError):
                push.send(opts, key)
            self.assertEqual(request.call_args.args[3], "/api/sessions/abc/chat")
        self.assertIsNone(push.claim("one"))
        for i in range(2):
            with self.store.db() as db:
                db.execute("UPDATE inbox_messages SET push_after=0")
            self.assertEqual(LatePush(self.bridge).claim("one"), key)
        with self.store.db() as db:
            db.execute("UPDATE inbox_messages SET push_after=0")
        self.assertIsNone(push.claim("one"))
        self.assertEqual(self.row(key)["push_state"], "push_failed")
        self.assertIn(
            "waiting", self.inbox.turn("one", "pending", None, "pending", True)
        )
        key = self.enqueue()
        self.tool("inbox_reply", id=key, text="next")
        with self.store.db() as db:
            db.executemany("INSERT INTO push_log VALUES('one',?)", [(time.time(),)] * 7)
        self.assertIsNone(push.claim("one"))

    def test_push_routing_for_bot_replies(self):
        push = LatePush(self.bridge)
        standalone = self.tool("send_to_bot", to="two", text="question")["id"]
        forwarded = self.tool(
            "send_to_bot", to="two", text="another", conversation_of=self.enqueue()
        )["id"]
        for key in (standalone, forwarded):
            self.inbox.tool("two", "inbox_reply", dict(id=key, text="answer"))
        self.assertEqual(push.claim("one"), forwarded)
        self.assertIsNone(push.claim("two"))
        self.assertEqual(self.inbox.marker("two", standalone, "delivery"), UNAVAILABLE)
        self.assertEqual(self.tool("message_status", id=standalone)["reply"], "answer")
        self.assertEqual(self.inbox.marker("two", standalone, "duplicate"), UNAVAILABLE)

    def test_connector_ranges_and_status(self):
        hosts = [
            "127.0.0.2",
            "[::1]",
            "10.0.0.1",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.1.1",
            "100.64.0.1",
            "100.127.255.255",
            "[fc00::1]",
            "[fdff::2]",
        ]
        listeners = [h + ":8767" for h in hosts]
        self.config(connector_listen=listeners)
        report = command("status", "--config", self.path)
        self.assertEqual(report["connector_listen"], listeners)
        self.assertEqual(
            [x["scope"] for x in report["connector_listeners"]],
            ["loopback"] * 2 + ["private"] * 8,
        )
        for h in [
            "0.0.0.0",
            "[::]",
            "8.8.8.8",
            "172.32.0.1",
            "100.128.0.1",
            "100.63.255.255",
            "169.254.1.1",
            "224.0.0.1",
            "[fe80::1]",
            "[ff02::1]",
            "[2001:db8::1]",
            "[::ffff:8.8.8.8]",
        ]:
            with self.subTest(h=h), self.assertRaises(UsageError):
                self.config(connector_listen=[h + ":8767"])
            with self.subTest(h=h), self.assertRaises(UsageError):
                self.config(connector_public_url="https://" + h)
        with self.assertRaisesRegex(UsageError, "public connector binds"):
            self.config(connector_allow_public_bind=True)
        self.config(listen=["8.8.8.8:8765"], connector_allow_public_bind=False)
        for h in hosts + [
            "localhost",
            "office",
            "box.local",
            "a.lan",
            "x.home.arpa",
            "x.tail.ts.net",
        ]:
            self.config(connector_public_url="https://" + h)
        for h in [
            "example.org",
            "box.lan.example",
            "office?",
            "a.ts.net?x",
            "134744072",
            "0x08080808",
            "a..lan",
        ]:
            with self.assertRaises(UsageError):
                self.config(connector_public_url="https://" + h)

    def test_stdio(self):
        key = self.enqueue()

        def rpc(n, method, **params):
            return dict(jsonrpc="2.0", id=n, method=method, params=params)

        note = dict(jsonrpc="2.0", method="notifications/initialized")
        requests = [
            rpc(1, "initialize"),
            note,
            [note],
            [note, rpc(2, "tools/list")],
            rpc(3, "tools/call", name="inbox_check"),
            rpc(4, "tools/call", name="inbox_claim", arguments=dict(id=key)),
            rpc(
                5, "tools/call", name="inbox_reply", arguments=dict(id=key, text="done")
            ),
            rpc(6, "tools/call", name="inbox_check", arguments=dict(limit=True)),
        ]
        cmd = [BIN, "mcp-stdio", "--bot", "one", "--config", self.path, "--json"]
        with transport() as (server, _), Bridge(self.cfg, server):
            result = subprocess.run(
                cmd,
                input="bad\n" + "".join(json.dumps(r) + "\n" for r in requests),
                text=True,
                capture_output=True,
                timeout=10,
                check=True,
            )
        self.assertEqual(result.stderr, "")
        error, init, batch, check, claim, reply, invalid = map(
            json.loads, result.stdout.splitlines()
        )
        self.assertEqual(error["error"]["code"], -32700)
        self.assertIn("protocolVersion", init["result"])
        self.assertEqual(len(batch), 1)
        self.assertIn("inbox_reply", [t["name"] for t in batch[0]["result"]["tools"]])
        self.assertEqual(check["result"]["structuredContent"]["messages"][0]["id"], key)
        self.assertFalse(claim["result"]["isError"])
        self.assertFalse(reply["result"]["isError"])
        self.assertTrue(invalid["result"]["isError"])
        self.assertEqual(self.row(key)["reply"], "done")
        with self.store.db() as db:
            self.assertTrue(
                db.execute(
                    "SELECT 1 FROM audit WHERE actor='bot:one' AND result='refused'"
                ).fetchone()
            )
        (self.root / "connector").unlink()
        for args in [cmd, [BIN, "mcp-stdio", "--json"], cmd[:3] + ["two"] + cmd[4:]]:
            result = subprocess.run(
                args, check=False, input="", text=True, capture_output=True, timeout=10
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertFalse(json.loads(result.stderr)["ok"])

    def test_marker_helpers_and_wrappers(self):
        from conduit_dev_bridge.selftest import call as request

        key = self.enqueue()
        self.tool("inbox_reply", id=key, text="private")
        marker = f"[conduit-bridge-delivery {key}]"
        with transport() as (server, _), Bridge(self.cfg, server) as bridge:

            def send(line, system=""):
                return chat(bridge, line, model="one", system=system)[1]["choices"][0][
                    "message"
                ]["content"]

            self.assertEqual(send(marker), UNAVAILABLE)
            bridge.cfg["bots"]["one"]["late_push"]["enabled"] = True
            title = request(
                bridge.base + "/v1/chat/completions",
                bridge.api,
                dict(
                    model="one",
                    messages=[dict(role="user", content=marker)],
                    response_format=dict(
                        type="json_schema", json_schema=dict(name="title")
                    ),
                ),
            )[1]
            self.assertEqual(
                json.loads(title["choices"][0]["message"]["content"])["title"], marker
            )
            self.assertEqual(send(marker, "Suggest follow-up questions"), "(pass)")
            for text in [
                "[Bot Chat] " + marker,
                marker + " trailing",
                discussion("User: @one " + marker),
            ]:
                self.assertEqual(send(text), UNAVAILABLE)
                self.assertEqual(
                    self.inbox.turn("one", text, None, "", True), UNAVAILABLE
                )
            self.assertNotIn("private", send(marker, discussion("User: @dev hello")))
            self.assertIsNone(self.row(key)["reservation"])
            self.assertIsNone(self.row(key)["delivered_at"])
            self.assertIn("private", send("\n" + marker + "\n"))
            with self.store.db() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM inbox_messages").fetchone()[0], 1
                )

    def test_push_warning_and_safe_failure(self):
        opts = dict(
            enabled=True, url="http://127.0.0.1:80/", key_file=str(self.root / "push")
        )
        self.raw["bots"]["two"]["late_push"] = dict(url="http://127.0.0.1")
        with redirect_stderr(io.StringIO()) as log:
            self.config(late_push=opts)
        self.assertIn("Warning", log.getvalue())
        push = LatePush(self.bridge)

        def fail(*args):
            self.bridge.closed.set()
            return 503, b"secret response"

        with (
            patch.object(push, "claim", return_value="m_x"),
            patch.object(push.transport, "request", side_effect=fail),
            redirect_stderr(io.StringIO()) as log,
        ):
            push.run("one", opts)
        self.assertEqual(log.getvalue(), "late push failed: PushHTTPError HTTP 503\n")

    def test_codex_sandbox(self):
        home = self.root / "home"
        account = home / ".codex"
        account.mkdir(parents=True)
        release = home / "release"
        binaries = release / "bin"
        binaries.mkdir(parents=True)
        (binaries / "codex").touch()
        (binaries / "codex-exec-server").touch()
        link = home / "codex"
        link.symlink_to(binaries / "codex")
        bot = {"_outbox": home / "state" / "pending.reply"}
        with (
            patch.dict(os.environ, {"HOME": str(home)}, clear=True),
            patch("sys.platform", "linux"),
            patch("shutil.which", return_value="/usr/bin/bwrap") as which,
        ):
            argv = codex_sandbox([str(link), "exec"], "/scratch", bot)
            self.assertEqual(argv[0], "/usr/bin/bwrap")
            self.assertEqual(argv[-2:], ["/opt/codex/bin/codex", "exec"])
            self.assertNotIn("/codex/auth.json", argv)
            (account / "auth.json").touch()
            argv = codex_sandbox([str(link)], "/scratch", bot)
            binds = {
                tuple(argv[i : i + 3])
                for i, flag in enumerate(argv)
                if flag in ("--bind", "--ro-bind", "--ro-bind-try")
            }
            self.assertEqual(
                binds,
                {
                    ("--ro-bind", "/usr", "/usr"),
                    ("--ro-bind", "/etc", "/etc"),
                    ("--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"),
                    ("--ro-bind", str(release), "/opt/codex"),
                    ("--ro-bind", str(account / "auth.json"), "/codex/auth.json"),
                    ("--bind", "/scratch", "/work"),
                },
            )
            os.environ["CODEX_HOME"] = str(home / "other")
            self.assertNotIn(
                "/codex/auth.json", codex_sandbox([str(link)], "/scratch", bot)
            )
            custom = home / "other" / "auth.json"
            custom.parent.mkdir()
            custom.touch()
            self.assertIn(str(custom), codex_sandbox([str(link)], "/scratch", bot))
            standalone = home / "standalone"
            standalone.touch()
            with self.assertRaisesRegex(ValueError, "separate install"):
                codex_sandbox([str(standalone)], "/scratch", bot)
            with (
                patch("sys.platform", "darwin"),
                self.assertRaisesRegex(ValueError, "Linux bubblewrap"),
            ):
                codex_sandbox([str(link)], "/scratch", bot)
            which.return_value = None
            with self.assertRaisesRegex(ValueError, "Linux bubblewrap"):
                codex_sandbox([str(link)], "/scratch", bot)

    def test_codex_failure_note(self):
        wrapper = self.root / "bwrap"
        wrapper.write_text("#!/bin/sh\nexit 1\n")
        wrapper.chmod(0o700)
        tool = Mock(
            side_effect=[
                {
                    "messages": [
                        {"id": "m_x", "status": "working", "attempts": 2, "body": "q"}
                    ]
                },
                {},
                {},
            ]
        )
        with (
            patch.dict(os.environ, PATH=str(self.root), CODEX_HOME=str(self.root)),
            patch("sys.platform", "linux"),
        ):
            poll(
                self.cfg,
                SimpleNamespace(once=True, interval=5),
                {"adapter": "codex", "adapter_command": ["/usr/bin/true"]},
                tool,
            )
        self.assertIn("bubblewrap", tool.call_args.kwargs["note"])
        self.assertEqual(tool.call_args.kwargs["status"], "needs_approval")

    def test_codex_output_symlink(self):
        (self.root / "last.txt").symlink_to(self.root / "config")
        with self.assertRaises(OSError):
            codex_reply(self.root)

    def test_local_commands(self):
        bot = self.raw["bots"]["one"]
        bot.update(adapter="command")
        with self.assertRaises(UsageError):
            self.config()
        install = self.root / "install"
        install.mkdir()
        script = install / "codex"
        wrapper = self.root / "bwrap"
        wrapper.write_text(f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
while '--setenv' in args:
    i = args.index('--setenv')
    os.environ[args[i+1]] = args[i+2]
    del args[i:i+3]
assert args[args.index('--bind')+1] == os.getcwd()
assert args[args.index('--chdir')+1] == '/work'
assert os.environ['HOME'] == '/work'
assert ('OPENAI_API_KEY' in os.environ) == ('--oss' in args)
cmd = args[args.index('--')+1:]
assert cmd[0] == '/opt/codex/codex'
assert cmd[-3:] == ['-o', '/work/last.txt', '-']
cmd[0] = args[args.index('/opt/codex')-1] + '/codex'
cmd[-2] = os.getcwd() + '/last.txt'
os.execv(cmd[0], cmd)
""")
        wrapper.chmod(0o700)
        script.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
out=json.dumps([sys.argv[1:],sys.stdin.read(),os.getcwd(),os.getenv('CODEX_HOME'),os.getenv('PRIVATE')])
if '-o' in sys.argv:
    Path(sys.argv[-2]).write_text(out)
    print('ignore this')
else:
    print(out)
""")
        script.chmod(0o700)
        with (
            patch.dict(
                os.environ,
                PATH=f"{self.root}:{install}",
                CODEX_HOME=str(self.root / "account"),
                PRIVATE="secret",
                OPENAI_API_KEY="fixture",
            ),
            patch("sys.platform", "linux"),
        ):
            bot.update(adapter_command=[str(script), "$(echo hi)"])
            argv, prompt, cwd, home, secret = json.loads(
                generate(bot, dict(body="question"), 5)
            )
            self.assertEqual(argv, ["$(echo hi)"])
            self.assertTrue(prompt.endswith("question"))
            self.assertFalse(Path(cwd).exists())
            self.assertIsNone(home)
            self.assertIsNone(secret)
            bot.update(adapter="codex")
            del bot["adapter_command"]
            argv, prompt, cwd, home, secret = json.loads(
                generate(bot, dict(body="question"), 5)
            )
            self.assertEqual(
                argv,
                [
                    "exec",
                    "--sandbox",
                    "read-only",
                    "--disable",
                    "shell_tool",
                    "--disable",
                    "unified_exec",
                    "--disable",
                    "apps",
                    "--disable",
                    "view_image",
                    "--disable",
                    "browser_use",
                    "--disable",
                    "computer_use",
                    "--disable",
                    "tool_suggest",
                    "--disable",
                    "skill_mcp_dependency_install",
                    "--disable",
                    "multi_agent",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--ignore-user-config",
                    "--ignore-rules",
                    "-c",
                    "project_doc_max_bytes=0",
                    "-c",
                    'web_search="disabled"',
                    "--color",
                    "never",
                    "-o",
                    cwd + "/last.txt",
                    "-",
                ],
            )
            self.assertEqual(home, "/codex")
            self.assertIsNone(secret)
            self.assertTrue(prompt.endswith("question"))
            options = [
                "-m",
                "a",
                "--model",
                "b",
                "-p",
                "c",
                "--profile",
                "d",
                "--oss",
                "--local-provider",
                "e",
                "--effort",
                "high",
            ]
            bot.update(
                adapter_command=[str(script), *options],
                adapter_allow_writes=True,
                adapter_env={"OPENAI_API_KEY": True},
            )
            custom = self.config()["bots"]["one"]
            custom_argv = json.loads(generate(custom, {"body": "question"}, 5))[0]
            self.assertEqual(custom_argv[:-2], ["exec", *options, *argv[1:-2]])
            script.write_text(
                f"#!{sys.executable}\nimport sys\nopen(sys.argv[-2],'w').close()\n"
            )
            with self.assertRaisesRegex(ValueError, "empty"):
                generate(bot, dict(body="question"), 5)
        for option in [
            "--yolo",
            "--remote",
            "--config x=y",
            "--enable shell_tool",
            "--sandbox read-only",
            "--model --yolo",
            "-m",
            "resume",
            "--",
            "--unknown",
            "--sandbox workspace-write",
            "--sandbox=danger-full-access",
            "--trust",
            "--approve-for-me",
            "--add-dir=/tmp",
            "-sworkspace-write",
            "-c sandbox_mode=workspace-write",
        ]:
            bot.update(
                adapter_command=["codex", "exec", *option.split()],
                adapter_allow_writes=False,
            )
            with self.assertRaises(UsageError):
                self.config()
            bot.update(adapter_allow_writes=True)
            with self.assertRaises(UsageError):
                self.config()
        for option in ["--cloud", "--dangerously-bypass-approvals-and-sandbox"]:
            bot.update(adapter_command=["codex", "exec", option])
            with self.assertRaises(UsageError):
                self.config()

    def test_daemon_retries_saved_reply(self):
        path = self.root / "pending.reply"
        saved = dict(id="m_x", text="private", reply_key="same")
        path.write_text(json.dumps(saved))
        self.args.once = False
        tool = Mock(
            side_effect=[ConnectionResetError("private")] * 6 + [{}, StopIteration()]
        )
        with (
            patch("time.sleep") as sleep,
            redirect_stderr(io.StringIO()) as log,
            self.assertRaises(StopIteration),
        ):
            poll(self.cfg, self.args, {"_outbox": path}, tool)
        self.assertEqual(
            sleep.call_args_list, [call(i) for i in [5, 10, 20, 40, 60, 60]]
        )
        self.assertEqual(tool.call_args_list[:-1], [call("inbox_reply", **saved)] * 7)
        self.assertNotIn("private", log.getvalue())
        self.assertFalse(path.exists())
