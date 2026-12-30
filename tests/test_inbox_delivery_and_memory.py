"""Inbox HTTP delivery and opt-in ACP memory with disposable local state."""

import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conduit_dev_bridge.adapters import generate
from conduit_dev_bridge.core import UsageError, load
from conduit_dev_bridge.inbox import Inbox
from conduit_dev_bridge.memory import Conversation, permits
from conduit_dev_bridge.push import LatePush, UNAVAILABLE
from conduit_dev_bridge.selftest import discussion
from conduit_dev_bridge.server import Bridge, Handler
from conduit_dev_bridge.store import Store


class Participation(unittest.TestCase):
    def config(self, **options):
        path = self.root / "cfg"
        path.write_text(
            json.dumps(
                dict(
                    state_dir=str(self.root),
                    api_key_file="unused",
                    reply_token_file="unused",
                    keepalive_s=0.01,
                    bots={"dev": dict(delivery="inbox", display_name="Dev", **options)},
                )
            )
        )
        return load(path)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = self.config(inbox_wait_direct_s=0.025, inbox_wait_group_s=0.025)
        self.bot = self.cfg["bots"]["dev"]
        self.store = Store(self.root)
        self.inbox = Inbox(self.store, self.cfg)
        self.handler = object.__new__(Handler)
        self.handler.bridge = SimpleNamespace(
            cfg=self.cfg,
            store=self.store,
            inbox=self.inbox,
            connector_tokens={"dev": True},
        )
        self.handler.info = {}
        self.handler.request_version = "HTTP/1.1"
        self.handler.requestline = "POST / HTTP/1.1"
        self.connect()

    def connect(self):
        server, self.client = socket.socketpair()
        self.handler.connection = self.enterContext(server)
        self.enterContext(self.client)

    def send(self, line, stream=False):
        self.handler.wfile = io.BytesIO()
        self.handler.complete(
            "dev",
            self.bot,
            dict(messages=[dict(role="user", content=line)], stream=stream),
        )
        body = self.handler.wfile.getvalue().split(b"\r\n\r\n")[1].decode()
        if stream:
            self.assertIn(": keepalive\n\n", body)
            body = next(line[6:] for line in body.splitlines() if '"content"' in line)
            return json.loads(body)["choices"][0]["delta"]["content"]
        return json.loads(body)["choices"][0]["message"]["content"]

    def queued(self):
        return self.inbox.tool("dev", "inbox_check", {})["messages"]

    def reply(self, key, text):
        self.inbox.tool("dev", "inbox_reply", dict(id=key, text=text))

    def test_wait_and_reserve(self):
        self.bot.update(inbox_wait_direct_s=1, inbox_wait_group_s=1)

        pushes = []
        workers = []

        def respond(key):
            self.reply(key, "result")
            pushes.append(LatePush(self.handler.bridge).claim("dev"))

        def notify(key):
            worker = threading.Timer(0.04, respond, args=[key])
            workers.append(worker)
            worker.start()

        self.inbox.notify = notify
        self.assertEqual(self.send("hello", True), "result")
        self.assertEqual(self.send(discussion("User: @dev hello")), "result")
        self.assertEqual(self.send("pending"), "Nothing pending for Dev.")
        for worker in workers:
            worker.join()
        self.assertEqual(pushes, [None, None])
        with self.store.db() as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM audit WHERE action='deliver'"
                ).fetchone()[0],
                2,
            )

    def test_room_scope_and_order(self):
        prompt = discussion("User: @dev hello").replace(
            "New messages", "Purpose: build\nNew messages"
        )
        self.assertEqual(self.send(prompt + "\n\nBot workstreams. extra"), "(pass)")
        self.assertIn(prompt, self.queued()[0]["body"])
        self.assertNotIn("workstreams", self.queued()[0]["body"])
        self.assertEqual(
            self.send(discussion("User: hello", "The room picked you to answer.")),
            "Sent to Dev. Dev will answer here on a later turn.",
        )
        for n, r in enumerate(self.queued()):
            self.reply(r["id"], f"late {n}")
        self.assertIsNone(LatePush(self.handler.bridge).claim("dev"))
        self.assertEqual(self.send("hi"), "Sent to Dev. Ask again later for the reply.")
        key = self.queued()[0]["id"]
        self.reply(key, "private")
        self.assertEqual(self.send(discussion("User: hi\nPeer: @dev hi")), "(pass)")
        self.assertEqual(
            self.send(discussion("User: hi").replace("Build", "Other")), "(pass)"
        )
        self.assertEqual(self.send(discussion("User: hi")), "late 0\n\nlate 1")
        self.assertEqual(self.send(discussion("User: hi")), "(pass)")
        self.assertEqual(self.queued(), [])
        self.bot["late_push"]["enabled"] = True
        marker = f"[conduit-bridge-delivery {key}]"
        self.assertEqual(self.send(discussion("User: @dev " + marker)), UNAVAILABLE)
        self.assertEqual(self.send(marker), "private")
        self.assertEqual(self.send(marker), UNAVAILABLE)
        self.assertEqual(
            self.send("again"), "Sent to Dev. The reply will show up here."
        )

    def test_late_before_inline(self):
        self.send(discussion("User: @dev previous"))
        self.reply(self.queued()[0]["id"], "first")
        self.inbox.notify = lambda key: self.reply(key, "second")
        self.assertEqual(self.send(discussion("User: @dev next")), "first\n\nsecond")

    def test_shutdown_during_wait(self):
        for field in ("api_key_file", "reply_token_file"):
            path = self.root / field
            path.write_text(field)
            self.cfg[field] = str(path)
        bridge = Bridge(self.cfg)
        self.bot["inbox_wait_direct_s"] = 5
        waiting = threading.Event()
        results = []

        def turn():
            results.append(
                bridge.inbox.turn(
                    "dev", "hello", None, None, True, "inline", heartbeat=waiting.set
                )
            )

        worker = threading.Thread(target=turn)
        worker.start()
        self.addCleanup(worker.join)
        try:
            self.assertTrue(waiting.wait(1))
            with bridge.store.db() as db:
                self.assertEqual(
                    db.execute("SELECT reservation FROM inbox_messages").fetchone()[0],
                    "inline",
                )
        finally:
            bridge.__exit__(None, None, None)
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results, ["Sent to Dev. Ask again later for the reply."])
        with bridge.store.db() as db:
            row = db.execute(
                "SELECT reservation, reservation_pid, delivered_at FROM inbox_messages"
            ).fetchone()
            self.assertEqual(tuple(row), (None, None, None))

    def test_forwarded_pending_recipient(self):
        self.cfg["bots"]["other"] = dict(self.bot, display_name="Ada")
        self.send("question")
        self.inbox.tool(
            "dev",
            "send_to_bot",
            dict(to="other", text="help", conversation_of=self.queued()[0]["id"]),
        )
        lines = self.send("pending").split("\n\n")
        self.assertIn("Still waiting for Dev", lines[0])
        self.assertIn("Still waiting for Ada", lines[1])

    def test_disconnect(self):
        self.bot["inbox_wait_direct_s"] = 2
        self.client.close()
        start = time.monotonic()
        with self.assertRaises(ConnectionResetError):
            self.send("question")
        self.assertLess(time.monotonic() - start, 1)
        key = self.queued()[0]["id"]
        self.connect()
        self.reply(key, "ready")
        self.assertEqual(
            self.send("what's pending?"),
            "Reply ready from Dev (sent 0 min ago).\nready",
        )

    def test_disconnect_before_inline_send(self):
        self.cfg["keepalive_s"] = 60

        def respond(key):
            self.reply(key, "ready")
            self.client.close()

        self.inbox.notify = respond
        for stream in (False, True):
            with self.assertRaises(ConnectionResetError):
                self.send("question", stream)
            with self.store.db() as db:
                row = db.execute(
                    "SELECT delivered_at, reservation, reservation_pid FROM inbox_messages ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(tuple(row), (None, None, None))
            self.connect()
            self.assertIn("ready", self.send("pending"))
            self.assertEqual(self.send("pending"), "Nothing pending for Dev.")

    def test_pull_bot_can_resume_during_wait(self):
        self.bot["inbox_wait_direct_s"] = 2
        steps = iter(("needs_approval", "working", "answered"))

        def advance(timeout):
            status = next(steps)
            if status == "answered":
                self.reply(key, "approved answer")
            else:
                self.inbox.tool(
                    "dev",
                    "inbox_update_status",
                    {"id": key, "status": status, "note": "waiting for user"},
                )

        def claim(message_id):
            nonlocal key
            key = message_id
            self.inbox.tool("dev", "inbox_claim", {"id": key})
            self.inbox.tool(
                "dev", "inbox_update_status", {"id": key, "status": "working"}
            )

        key = None
        self.inbox.notify = claim
        with patch.object(self.inbox.closed, "wait", side_effect=advance):
            self.assertEqual(self.send("question"), "approved answer")

    def test_adapter_failure_during_wait(self):
        self.bot.update(inbox_wait_direct_s=5, inbox_wait_group_s=5)

        def fail(key):
            self.inbox.tool("dev", "inbox_claim", {"id": key})
            for status in ("working", "needs_approval"):
                self.inbox.tool(
                    "dev",
                    "inbox_update_status",
                    {"id": key, "status": status, "note": "adapter invalid reply"},
                )

        for message in ("question", discussion("User: @dev question")):
            with self.subTest(message=message):
                self.inbox.notify = lambda key: threading.Timer(
                    0.04, fail, args=[key]
                ).start()
                start = time.monotonic()
                self.assertEqual(
                    self.send(message),
                    "Dev couldn't answer this message. Please ask again.",
                )
                self.assertLess(time.monotonic() - start, 2)
        with self.store.db() as db:
            rows = db.execute(
                "SELECT status,reservation,reservation_pid,delivered_at FROM inbox_messages"
            ).fetchall()
            self.assertEqual(
                [tuple(r) for r in rows], [("needs_approval", None, None, None)] * 2
            )

    def test_pull_bot_still_waits_while_queued(self):
        start = time.monotonic()
        self.assertEqual(
            self.send("hello"), "Sent to Dev. Ask again later for the reply."
        )
        self.assertGreaterEqual(time.monotonic() - start, 0.025)
        self.assertEqual(self.queued()[0]["status"], "queued")

    def test_canceled_during_wait(self):
        def cancel(key):
            self.inbox.turn("dev", "cancel " + key, None, key, True)

        self.inbox.notify = cancel
        self.assertEqual(self.send("question"), "That message was canceled.")
        with self.store.db() as db:
            row = db.execute(
                "SELECT status, reservation, delivered_at FROM inbox_messages"
            ).fetchone()
            self.assertEqual(tuple(row), ("canceled", None, None))

    def test_read_scope(self):
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        project = self.root / "work/project"
        project.mkdir(parents=True)
        state = self.root / "data/state"
        config = self.root / "settings/bridge"
        for root in (state, config):
            root.mkdir(parents=True)
            (project / root.name).symlink_to(root)

        def allowed(tool, path):
            return permits(
                dict(toolCall=dict(title=tool, rawInput=dict(path=str(path)))),
                [],
                project,
                (state, config),
            )

        for path in (
            "/proc/self/environ",
            "/sys/kernel",
            "/dev/fd/0",
            "/run/user/x",
            "~/.config/gh/config.yml",
            "~/.docker/config.json",
            ".npmrc",
            ".pypirc",
            "~/.kube/config",
            "~/.codex/auth.json",
            "credentials.toml",
            "~/.local/share/devin/credentials-v2",
            "~/.hermes/profiles/a/.env",
            "x.key",
            "auth.json",
            "hosts.yml",
            state / "other",
            config / "other",
            "state/other",
            "bridge/other",
        ):
            self.assertFalse(allowed("read", path), path)
        for tool in ("grep", "glob", "list", "list_directory", "ls"):
            for path in (
                "/",
                "~",
                "~/.config",
                "~/.docker",
                "~/.local/share/devin",
                state.parent,
                config.parent,
                "state",
                "bridge",
                "/proc",
            ):
                self.assertFalse(allowed(tool, path), (tool, path))
        for tool in ("read", "grep", "glob", "list_files"):
            for path in (
                "~/work/project/src",
                "~/.local/share/devin/memory",
            ):
                self.assertTrue(allowed(tool, path), (tool, path))
        src = project / "src"
        src.mkdir()
        (src / "main.py").touch()
        self.assertTrue(allowed("grep", "src"))
        (src / "private.key").touch()
        self.assertFalse(allowed("grep", "src"))
        self.assertTrue(allowed("read", "src/main.py"))
        self.assertTrue(allowed("read", "README.md"))
        self.assertFalse(allowed("glob", "~/**/notes"))

    def test_devin_session_privacy(self):
        xdg = self.root / "xdg"
        self.enterContext(
            patch.dict(os.environ, HOME=str(self.root), XDG_DATA_HOME=str(xdg))
        )

        def allowed(tool, path):
            call = dict(title=tool, rawInput=dict(path=str(path)))
            return permits(dict(toolCall=call), [], self.root)

        for data in (self.root / ".local/share/devin", xdg / "devin"):
            memory = data / "memory"
            memory.mkdir(parents=True)
            (memory / "README.md").touch()
            for name in ("sessions.db", "transcripts/chat", "summaries/chat"):
                self.assertFalse(allowed("read", data / "cli" / name))
            self.assertTrue(allowed("read", memory / "README.md"))
            for tool in ("grep", "glob", "list"):
                self.assertFalse(allowed(tool, data.parent))
                self.assertFalse(allowed(tool, data))
                self.assertFalse(allowed(tool, data / "cli"))
                self.assertTrue(allowed(tool, memory))
            (memory / "alias").symlink_to(data / "cli")
            self.assertFalse(allowed("grep", memory))
            self.assertFalse(allowed("read", memory / "alias/chat"))

        self.assertFalse(allowed("read", "~/.config/devin/mcp_config.json"))
        for name in ("sessions.db", "sessions.db-wal", "sessions.db.backup"):
            self.assertFalse(allowed("read", self.root / name))
        (self.root / "project").mkdir()
        (self.root / "project/sessions.db-shm").touch()
        self.assertFalse(allowed("grep", "project"))

    def test_memory_config_scope(self):
        state = self.root / "state"
        config = self.root / "settings/config.json"
        config.parent.mkdir()
        project = self.root / "project"
        bot = dict(
            adapter="devin",
            delivery="inbox",
            adapter_memory_mode=True,
            adapter_cwd=str(project),
            adapter_memory_mcp_read_ops=["gbrain:query"],
        )
        config.write_text(
            json.dumps(
                dict(
                    state_dir=str(state),
                    api_key_file="unused",
                    reply_token_file="unused",
                    bots={"dev": bot},
                )
            )
        )
        bot = load(config)["bots"]["dev"]
        bot["_outbox"] = state / "a.reply"
        memory = Conversation(bot, dict(bot="dev", conversation="direct:dev"))
        self.assertEqual(memory.cwd, project)
        self.assertEqual(memory.read_ops, ["gbrain:query"])
        for path in (state / "data", config.parent / "other", "/proc/self/environ"):
            self.assertFalse(
                permits(
                    dict(toolCall=dict(title=f"Read {path}")),
                    memory.servers,
                    memory.cwd,
                    memory.denied,
                )
            )
        self.assertTrue(
            permits(
                dict(toolCall=dict(title="grep")),
                memory.servers,
                memory.cwd,
                memory.denied,
            )
        )

    def test_memory_denies_configured_files_and_home(self):
        files = [self.root / f"data{i}" for i in range(10)]
        for path in files[:-1]:
            path.touch()
        alias = self.root / "alias"
        alias.symlink_to(files[0])
        config = self.root / "settings.json"
        state = self.root / "state"
        config.write_text(
            json.dumps(
                dict(
                    state_dir=str(state),
                    api_key_file=str(alias),
                    reply_token_file="~/data1",
                    api_key_env="TEST_API",
                    reply_token_env="TEST_REPLY",
                    bots=dict(
                        dev=dict(
                            delivery="inbox", adapter="devin", adapter_memory_mode=True
                        ),
                        other=dict(
                            delivery="inbox",
                            connector_token_file=str(files[2]),
                            reply_token_file=str(files[3]),
                            webhook_secret_file=str(files[4]),
                            late_push=dict(key_file=str(files[5])),
                            connector_token_env="TEST_CONNECTOR",
                            reply_token_env="TEST_OTHER",
                        ),
                    ),
                )
            )
        )
        with patch.dict(
            os.environ,
            HOME=str(self.root),
            TEST_API=str(files[6]),
            TEST_REPLY=str(files[7]),
            TEST_CONNECTOR=str(files[8]),
            TEST_OTHER=str(files[9]),
        ):
            bot = load(config)["bots"]["dev"]
            files[-1].touch()  # An environment path may be populated after load.
            bot["_outbox"] = state / "a.reply"
            memory = Conversation(bot, dict(bot="dev", conversation="direct:dev"))

            def allowed(path):
                return permits(
                    dict(toolCall=dict(title=f"Read {path}")),
                    memory.servers,
                    memory.cwd,
                    memory.denied,
                )

            for path in (config, alias, *files):
                with self.subTest(path=path):
                    self.assertFalse(allowed(path))
            self.assertFalse(allowed(self.root / "notes.txt"))

    def test_mcp_operations(self):
        def allowed(op, ops=(), server="gbrain"):
            return permits(
                dict(toolCall=dict(toolName=f"mcp__{server}__{op}")),
                ["gbrain", "other"],
                self.root,
                read_ops=ops,
            )

        self.assertTrue(allowed("recall"))
        self.assertFalse(allowed("query"))
        self.assertFalse(allowed("search_notes"))
        ops = ["gbrain:query", "gbrain:search_notes"]
        self.assertTrue(allowed("query", ops))
        self.assertTrue(allowed("search_notes", ops))
        self.assertFalse(allowed("query", ops, "other"))
        self.assertFalse(allowed("query_more", ops))
        for word in "create update delete put set write replace add remove edit insert save store patch upsert append forget purge drop exec run send post".split():
            op = "get_" + word.upper() + "_note"
            self.assertFalse(allowed(op, ["gbrain:" + op]), word)

    def test_commands(self):
        self.send("question")
        key = self.queued()[0]["id"]
        self.inbox.tool("dev", "inbox_claim", dict(id=key))
        self.assertEqual(
            self.send("status"),
            f"Still waiting for Dev (sent 0 min ago, picked up). ({key})",
        )
        self.assertEqual(self.send("cancel " + key), "Canceled the message to Dev.")
        self.assertEqual(self.send("cancel all"), "There is nothing to cancel.")
        self.send("one")
        self.send("two")
        self.assertEqual(self.send("cancel all"), "Canceled 2 messages.")

    def test_configuration(self):
        bot = self.config(adapter="devin")["bots"]["dev"]
        self.assertFalse(bot["adapter_memory_mode"])
        self.assertEqual(bot["adapter_memory_mcp_read_ops"], [])
        self.assertEqual(bot["adapter_memory_mcp_allow"], ["gbrain"])
        self.assertEqual(
            (bot["inbox_wait_direct_s"], bot["inbox_wait_group_s"]), (120, 300)
        )
        for key in ("inbox_wait_direct_s", "inbox_wait_group_s"):
            for value in (True, -1, 1501, "0", float("nan")):
                with self.assertRaises(UsageError):
                    self.config(**{key: value})
        for change in (
            dict(adapter="pull"),
            dict(adapter_memory_mode=1),
            dict(adapter_memory_mcp_allow="x"),
            dict(adapter_memory_mcp_allow=["*"]),
            dict(adapter_memory_mcp_read_ops="gbrain:query"),
            dict(adapter_memory_mcp_read_ops=["gbrain:*"]),
            dict(adapter_memory_mcp_read_ops=["query"]),
            dict(adapter_cwd="relative"),
            dict(adapter_allow_writes=True),
            dict(adapter_isolate_data_home=True),
        ):
            with self.assertRaises(UsageError):
                self.config(
                    **(dict(adapter="devin", adapter_memory_mode=True) | change)
                )

    def test_permissions(self):
        def allowed(**call):
            return permits(dict(toolCall=call), ["gbrain"], self.root / "project")

        self.assertFalse(allowed(title="Read"))
        for tool in ("grep", "glob", "ls", "skill", "mcp__gbrain__search"):
            self.assertTrue(allowed(title=tool))
        for tool in (
            "write",
            "edit",
            "exec",
            "web_search",
            "fetch",
            "browser",
            "run_subagent",
            "mcp__other__read",
            "",
        ):
            self.assertFalse(allowed(title=tool))
        for path in (
            ".ssh/config",
            "credentials",
            "foo/.env.local",
            "id_rsa",
            "id_ed25519",
            "token",
            "secret",
            ".config/conduit-x/a",
            ".netrc",
            ".git-credentials",
            ".aws/x",
            ".gnupg/x",
            "cookies",
            "a.key",
            "a.pem",
        ):
            self.assertFalse(allowed(kind="read", locations=[dict(path=path)]), path)
        self.assertFalse(allowed(kind="execute", title="Read"))
        self.assertFalse(allowed(kind="search"))
        self.assertFalse(allowed(kind="read", rawInput={"tool": "exec"}))
        self.assertFalse(allowed(title="mcp__gbrain__write"))
        self.assertFalse(allowed(title="mcp__gbrain__search", server="other"))
        self.assertTrue(allowed(kind="mcp", serverName="gbrain", toolName="search"))

    def test_acp_memory(self):
        exe = self.root / "fake"
        exe.write_text("#!" + sys.executable + "\n" + AGENT)
        exe.chmod(0o700)
        bot = self.config(
            adapter="devin", adapter_command=[str(exe)], adapter_memory_mode=True
        )["bots"]["dev"]
        bot["_outbox"] = self.root / "adapter.reply"
        self.send("unrelated")
        self.reply(self.queued()[0]["id"], "private")
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(
            os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / "normal")
        ):
            for n in range(3):
                self.send(discussion(f"User: @dev request {n}"))
                row = self.queued()[0]
                self.assertEqual(generate(bot, row, 5), "fresh")
                self.reply(row["id"], f"reply {n}")
        cwd = home / ".local/share/conduit-devin-work/dev"
        self.assertEqual((home / "cwd").read_text(), str(cwd))
        self.assertEqual(cwd.stat().st_mode & 0o777, 0o700)
        mapping = self.root / "adapter.sessions.json"
        self.assertEqual(mapping.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(mapping.read_text()), {"group:Build": "s2"})
        prompts = json.loads((home / "prompts").read_text())
        self.assertNotIn("reply 0", prompts[1])
        self.assertIn("reply 0", prompts[2])
        self.assertLess(prompts[2].index("reply 0"), prompts[2].index("reply 1"))
        self.assertNotIn("private", prompts[2])


AGENT = r"""
import json,sys,os
from pathlib import Path
home=Path.home()
assert os.environ["XDG_CONFIG_HOME"]==str(home/"normal")
assert sys.argv[1]=="--config" and sys.argv[3:]==["acp","--process-model","in-process"]
assert json.loads(Path(sys.argv[2]).read_text())["version"]==1
log=home/"prompts"
prompts=json.loads(log.read_text()) if log.exists() else []
n=len(prompts)
def send(**msg): print(json.dumps(msg),flush=True)
def chunk(text):
    send(method="session/update",params=dict(update=dict(sessionUpdate="agent_message_chunk",content=dict(type="text",text=text))))
methods=[]
for line in sys.stdin:
    msg=json.loads(line)
    m,p=msg["method"],msg["params"]
    methods.append(m)
    result={}
    if m in ("session/new","session/load"):
        assert p["cwd"]==os.getcwd() and p["mcpServers"]==[]
        if n==0:
            (home/"cwd").write_text(os.getcwd())
        assert (home/"cwd").read_text()==os.getcwd()
        if m=="session/load":
            assert p["sessionId"]=="s0"
            chunk("stale")
            if n==2:
                send(id=msg["id"],error=dict(code=-1,message="missing"))
                continue
        else:
            result=dict(sessionId=f"s{n}")
    if m=="session/set_mode":
        assert p==dict(sessionId="s0" if n<2 else "s2",modeId="ask")
    if m=="session/prompt":
        assert methods[-2]=="session/set_mode"
        assert ("session/load" in methods)==(n>0)
        prompt=p["prompt"][0]["text"]
        assert "group discussion" in prompt and "You have no tools" not in prompt
        log.write_text(json.dumps(prompts+[prompt]))
        for tool,allowed in [({"kind":"read","title":"Read file","rawInput":{"path":"file"}},True),({"title":"mcp__gbrain__search"},True),({"kind":"execute"},False),({"kind":"read","rawInput":{"path":".env"}},False),({},False)]:
            send(id=99,method="session/request_permission",params=dict(toolCall=tool,options=[dict(kind=k+"_once",optionId=k) for k in ("allow","reject")]))
            assert json.loads(next(sys.stdin))["result"]["outcome"]["optionId"]==("allow" if allowed else "reject")
        chunk("fresh")
        result=dict(stopReason="end_turn")
    send(id=msg["id"],result=result)
"""
