"""Devin memory policy, including tools that bypass permission requests."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from conduit_dev_bridge.adapters import DEVIN_CONFIG, acp, generate, poll
from conduit_dev_bridge.memory import Conversation, permits, read_roots
from conduit_dev_bridge.memory_config import MemoryPolicyError, generated_config


class MemoryLimits(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                HOME=str(self.home),
                XDG_CONFIG_HOME=str(self.home / "cfg"),
                XDG_DATA_HOME=str(self.home / "data"),
            )
        )
        self.source = self.home / "cfg/devin/config.json"
        self.source.parent.mkdir(parents=True)
        state = self.home / "state"
        state.mkdir()
        self.bot = {
            "adapter": "devin",
            "adapter_memory_mode": True,
            "adapter_memory_mcp_allow": ["gbrain"],
            "display_name": "Dev",
            "_outbox": state / "bot.reply",
            "adapter_cwd": str(self.home / "work"),
        }
        self.row = {
            "bot": "dev",
            "conversation": "direct:dev",
            "kind": "direct",
            "body": "question",
        }
        self.memory = Conversation(self.bot, self.row)

    def test_config(self):
        original = {
            "version": 1,
            "model": "test",
            "hooks": {"event": ["keep"]},
            "permissions": {"allow": ["read"], "deny": ["original"]},
        }
        self.source.write_text(json.dumps(original))
        self.source.with_name("mcp_config.json").write_text(
            json.dumps({"mcpServers": {"extra": {}}})
        )
        data = self.home / "data/devin"
        (data / "memory").mkdir(parents=True)
        (data / "cli").mkdir()
        (self.home / "other").touch()
        with generated_config(self.memory) as path:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            config = json.loads(path.read_text())
            self.assertEqual(config["hooks"], original["hooks"])
            self.assertEqual(config["permissions"]["allow"], ["read"])
            deny = config["permissions"]["deny"]
            for rule in (
                "original",
                "exec",
                "write",
                "grep",
                "glob",
                "Write(/**)",
                "mcp__extra__*",
                "mcp__context__*",
                "mcp__gbrain__put_page",
                "mcp__gbrain__request_tools",
                "mcp__gbrain__memory_write",
                f"Read({data}/cli)",
                f"Read({data}/cli/**)",
                f"Read({self.home}/other)",
                "Read(/proc/**)",
                f"Read({self.home}/state/**)",
            ):
                self.assertIn(rule, deny)
            for root in (
                self.memory.cwd,
                data / "memory",
                self.source.parent / "skills",
            ):
                for parent in (root, *root.parents):
                    self.assertNotIn(f"Read({parent}/**)", deny)
            for op in (
                "query",
                "memory_recall",
                "get_page",
                "chronicle_day",
                "find_experts",
            ):
                self.assertNotIn("mcp__gbrain__" + op, deny)
        self.assertFalse(path.exists())
        self.assertEqual(self.source.read_text(), json.dumps(original))
        self.source.write_text('{"model":"new"}')
        with generated_config(self.memory) as path:
            self.assertEqual(json.loads(path.read_text())["model"], "new")

    def test_devin_identity(self):
        def allowed(call, servers=("gbrain",)):
            return permits({"toolCall": call}, servers, self.memory.cwd)

        path = str(self.memory.cwd / "notes")
        read = {
            "title": "Read file",
            "kind": "read",
            "locations": [{"path": path}],
            "rawInput": {"file_path": path},
            "_meta": {"cognition.ai/inferenceToolName": "read"},
        }
        self.assertTrue(allowed(read))
        self.assertFalse(allowed(dict(read, rawInput={"file_path": "/etc/passwd"})))
        self.assertFalse(
            allowed(dict(read, _meta={"cognition.ai/inferenceToolName": "unknown"}))
        )
        listing = {
            "title": "Listed MCP tools for gbrain",
            "rawInput": {"server_name": "gbrain"},
            "_meta": {"cognition.ai/inferenceToolName": "mcp_list_tools"},
        }
        resource = {
            "title": "Read MCP resource gbrain://capabilities",
            "rawInput": {
                "server_name": "gbrain",
                "resource_uri": "gbrain://capabilities",
            },
            "_meta": {"cognition.ai/inferenceToolName": "mcp_read_resource"},
        }
        for call in (listing, resource):
            self.assertTrue(allowed(call))
            self.assertFalse(allowed(call, []))
            self.assertFalse(allowed(dict(call, rawInput={})))
            self.assertFalse(
                allowed(
                    dict(call, rawInput=dict(call["rawInput"], server_name="other")),
                    ["other", "gbrain"],
                )
            )
        self.assertFalse(
            allowed(
                dict(
                    resource,
                    rawInput={
                        "server_name": "gbrain",
                        "resource_uri": "other://capabilities",
                    },
                )
            )
        )
        for server, op, expected in (
            ("gbrain", "recall", True),
            ("gbrain", "request_tools", False),
            ("gbrain", "unknown", False),
            ("other", "recall", False),
        ):
            name = f"mcp__{server}__{op}"
            call = {
                "title": f"Calling {op} from {server}",
                "rawInput": {"query": "notes"},
                "_meta": {
                    "cognition.ai/toolName": name,
                    "cognition.ai/eventType": "mcp_tool_call",
                    "cognition.ai/inferenceToolName": name,
                },
            }
            self.assertEqual(allowed(call), expected)
            call["_meta"]["cognition.ai/inferenceToolName"] = "mcp_call_tool"
            self.assertEqual(allowed(call), expected)
            call["_meta"]["cognition.ai/toolName"] = "mcp__other__recall"
            self.assertFalse(allowed(call))

    def test_sources_and_ancestor_rules(self):
        self.source.write_text('{"read_config_from":{"claude":true}}')
        for index, path in enumerate(
            (
                self.home / ".devin/mcp_config.json",
                self.memory.cwd / ".devin/mcp_config.json",
                self.memory.cwd / ".devin/config.json",
            )
        ):
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"mcpServers": {f"extra{index}": {}}}))
        with generated_config(self.memory) as path:
            config = json.loads(path.read_text())
            imports = config["read_config_from"]
            for key in ("claude", "codex", "cursor", "windsurf"):
                self.assertIs(imports[key], False)
            deny = config["permissions"]["deny"]
            for index in range(3):
                self.assertIn(f"mcp__extra{index}__*", deny)
            roots = read_roots(self.memory.cwd)
            for root in roots | {p.resolve() for p in roots}:
                for parent in root.parents:
                    self.assertNotIn(f"Read({parent})", deny)
                    self.assertNotIn(f"Read({parent / '*'})", deny)
            for name in ("later", "w*"):
                target = self.home / name
                target.touch()
                self.assertFalse(
                    permits(
                        {
                            "toolCall": {
                                "kind": "read",
                                "rawInput": {"path": str(target)},
                            }
                        },
                        [],
                        self.memory.cwd,
                    )
                )

    def test_glob_siblings_skip_only_their_own_denials(self):
        ordinary = self.home / "other"
        ordinary.touch()
        siblings = [self.home / ("other" + char) for char in "*?[]{}\\"]
        for sibling in siblings:
            sibling.touch()
        with generated_config(self.memory) as config:
            deny = json.loads(config.read_text())["permissions"]["deny"]
        for suffix in ("", "/**"):
            self.assertIn(f"Read({ordinary}{suffix})", deny)
            for sibling in siblings:
                self.assertNotIn(f"Read({sibling}{suffix})", deny)

    def test_configured_glob_sibling_fails_closed(self):
        sibling = self.home / "private[1]"
        sibling.touch()
        self.bot["_memory_denied"] = [sibling]
        with self.assertRaisesRegex(MemoryPolicyError, "glob characters"):
            with generated_config(Conversation(self.bot, self.row)):
                self.fail("unsafe config generated")

    def test_configured_glob_path_clears_session(self):
        self.memory.save("existing")
        self.bot["_memory_denied"] = [self.memory.cwd / "private[1]"]
        with self.assertRaisesRegex(MemoryPolicyError, "glob characters"):
            generate(self.bot, self.row, 5)
        self.assertEqual(json.loads(self.memory.path.read_text()), {})

    def test_session_recovery(self):
        self.memory.sessions["other"] = "untouched"
        self.memory.save("existing")
        methods = []
        blocked = {
            "sessionUpdate": "tool_call",
            "kind": "read",
            "toolName": "read_file",
            "toolCallId": "r",
            "rawInput": {"path": "/etc/private"},
        }
        completed = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "r",
            "status": "completed",
        }

        def turn(updates=(), stop="end_turn", crash=False):
            def invoke(argv, bot, prompt, scratch, timeout, adapter):
                proc = Mock()

                def responses():
                    for request_id in (1, 2, 3, 4):
                        yield json.dumps(
                            {"id": request_id, "result": {"sessionId": "new"}}
                        )
                    self.assertEqual(
                        json.loads(self.memory.path.read_text()), {"other": "untouched"}
                    )
                    for update in updates:
                        yield json.dumps(
                            {"method": "session/update", "params": {"update": update}}
                        )
                    if stop:
                        yield json.dumps({"id": 5, "result": {"stopReason": stop}})

                proc.stdout = responses()
                answer = acp(proc, prompt, scratch, False, 0, bot["_memory"])
                methods.append(
                    [
                        json.loads(c.args[0])["method"]
                        for c in proc.stdin.write.call_args_list
                    ]
                )
                if crash:
                    raise ValueError("ACP process failed")
                return answer

            with patch("conduit_dev_bridge.adapters.invoke", invoke):
                generate(self.bot, self.row, 5)

        for updates, stop, crash, error in (
            ([blocked, completed], "end_turn", False, MemoryPolicyError),
            ([blocked], "end_turn", False, MemoryPolicyError),
            ([], None, False, ValueError),
            ([], "cancelled", False, ValueError),
            ([], "end_turn", True, ValueError),
        ):
            with self.subTest(stop=stop, updates=updates, crash=crash):
                with self.assertRaises(error):
                    turn(updates, stop, crash)
                self.assertEqual(
                    json.loads(self.memory.path.read_text()), {"other": "untouched"}
                )
                with patch.object(
                    Conversation, "history", return_value="history"
                ) as history:
                    turn()
                    history.assert_called_once()
                self.assertIn("session/new", methods[-1])
                self.assertNotIn("session/load", methods[-1])
                self.assertEqual(Conversation(self.bot, self.row).session, "new")
                turn()
                self.assertIn("session/load", methods[-1])
                self.assertNotIn("session/new", methods[-1])

    def test_load_replay(self):
        exe = self.home / "agent"
        self.bot["adapter_command"] = [str(exe)]
        self.memory.save("id")
        exe.write_text("#!" + sys.executable + "\ncall=None\n" + AGENT)
        exe.chmod(0o700)
        self.assertEqual(generate(self.bot, self.row, 5), "fresh")

    def test_overflow_scope(self):
        with generated_config(self.memory) as config:
            deny = json.loads(config.read_text())["permissions"]["deny"]
            self.assertIn("Read(/tmp/devin-overflows-*/**)", deny)
        for uid in (os.getuid(), 1001):
            path = f"/tmp/devin-overflows-{uid}/example/content.txt"
            alias = self.memory.cwd / str(uid)
            alias.symlink_to(path)
            for target, cwd in (
                (path, self.memory.cwd),
                (path, "/tmp"),
                (alias, self.memory.cwd),
            ):
                call = {"kind": "read", "rawInput": {"file_path": str(target)}}
                self.assertFalse(permits({"toolCall": call}, [], cwd))

    def test_search_notifications(self):
        path = "/tmp/devin-overflows-1000/example/content.txt"
        grep = {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-81b9df8b",
            "title": """Search for '"fact_id"'""",
            "kind": "search",
            "locations": [{"path": path}],
            "rawInput": {"query": '"fact_id"', "path": path},
            "_meta": {"cognition.ai/inferenceToolName": "grep"},
        }
        denied = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": grep["toolCallId"],
            "status": "failed",
            "content": [
                {
                    "type": "content",
                    "content": {
                        "type": "text",
                        "text": f"Read access to '{path}' was denied by a deny rule in the user settings.",
                    },
                }
            ],
            "_meta": {
                "cognition.ai/rejected": True,
                "cognition.ai/inferenceToolName": "grep",
            },
        }

        def prompt(*updates):
            self.memory.session = "existing"
            messages = [{"id": i, "result": {}} for i in (1, 2, 4)]
            messages.extend(
                {"method": "session/update", "params": {"update": u}} for u in updates
            )
            messages.append({"id": 5, "result": {"stopReason": "end_turn"}})
            proc = Mock(stdout=map(json.dumps, messages))
            return acp(proc, "question", str(self.memory.cwd), False, 0, self.memory)

        reply = {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "ok"},
        }
        listing = {
            "sessionUpdate": "tool_call",
            "title": "Listed MCP tools for gbrain",
            "rawInput": {"server_name": "gbrain"},
            "_meta": {"cognition.ai/inferenceToolName": "mcp_list_tools"},
        }
        recall = {
            "sessionUpdate": "tool_call",
            "title": "Calling recall from gbrain",
            "rawInput": {"query": "Conduit", "limit": 100},
            "_meta": {
                "cognition.ai/toolName": "mcp__gbrain__recall",
                "cognition.ai/eventType": "mcp_tool_call",
                "cognition.ai/inferenceToolName": "mcp_call_tool",
            },
        }
        self.assertEqual(prompt(listing, recall, grep, denied, reply), "ok")
        for call in (
            dict(grep, kind="glob", _meta={"cognition.ai/inferenceToolName": "glob"}),
            dict(grep, kind="other"),
        ):
            self.assertEqual(prompt(call, denied, reply), "ok")
        for updates in (
            (dict(grep, _meta={}), denied),
            (dict(grep, kind="glob", _meta={}), denied),
            (grep,),
            (grep, dict(denied, status="completed")),
            (grep, dict(denied, _meta={})),
            (grep, dict(denied, toolCallId="other")),
            (grep, dict(grep, toolCallId="other"), denied),
            (dict(grep, toolCallId=None), denied),
            (dict(grep, status="completed"), denied),
            (dict(grep, status="failed"), denied),
            (dict(grep, rawInput={"server_name": "other"}), denied),
            (dict(grep, toolName="mcp__other__search"), denied),
            *(
                (dict(grep, kind=k), denied)
                for k in ("execute", "exec", "edit", "write", "fetch", "mcp")
            ),
        ):
            with self.subTest(updates=updates), self.assertRaises(MemoryPolicyError):
                prompt(*updates, reply)

    def test_retry_budget(self):
        with (
            patch(
                "conduit_dev_bridge.adapters.invoke",
                side_effect=[MemoryPolicyError("blocked"), "ok"],
            ) as invoke,
            patch(
                "conduit_dev_bridge.adapters.time.monotonic",
                side_effect=[100, 110, 112],
            ),
        ):
            self.assertEqual(generate(self.bot, self.row, 30), "ok")
            self.assertEqual(invoke.call_args.args[4], 18)
        with (
            patch(
                "conduit_dev_bridge.adapters.invoke",
                side_effect=MemoryPolicyError("blocked"),
            ) as invoke,
            patch("conduit_dev_bridge.adapters.time.monotonic", side_effect=[100, 129]),
            self.assertRaises(MemoryPolicyError),
        ):
            generate(self.bot, self.row, 30)
        invoke.assert_called_once()

    def install_retry_agent(self):
        exe = self.home / "agent"
        exe.write_text("#!" + sys.executable + "\n" + RETRY_AGENT)
        exe.chmod(0o700)
        self.bot["adapter_command"] = [str(exe)]
        self.row.update(id="current", status="working")

    def test_retry_completed_read_aborts(self):
        self.install_retry_agent()
        (self.home / "completed").touch()
        with self.assertRaisesRegex(
            MemoryPolicyError, "blocked Devin tool .*retry failed"
        ):
            generate(self.bot, self.row, 30)
        self.assertIsNone(Conversation(self.bot, self.row).session)

    def test_group_retry_keeps_reply_after_rejection(self):
        self.install_retry_agent()
        self.row.update(kind="group", conversation="group:room")
        (self.home / "rejected").touch()
        self.assertEqual(generate(self.bot, self.row, 30), "recovered")
        first, retry = map(json.loads, (self.home / "log").read_text().splitlines())
        for attempt in (first, retry):
            self.assertIn(
                "You are Dev, a teammate in a Conduit conversation.", attempt["prompt"]
            )
            self.assertIn(
                "This is a group discussion. Your reply is posted as Dev.",
                attempt["prompt"],
            )
        self.assertIsNone(Conversation(self.bot, self.row).session)

    def test_confined_retry(self):
        self.memory.save("blocked-session")
        self.install_retry_agent()
        with sqlite3.connect(self.home / "state/turns.sqlite3") as db:
            db.execute(
                "CREATE TABLE inbox_messages(id,bot,conversation,status,created_at,sender,body,reply)"
            )
            db.executemany(
                "INSERT INTO inbox_messages VALUES (?, 'dev','direct:dev',?,?,'user',?,?)",
                [
                    ("old", "answered", 1, "earlier question", "earlier answer"),
                    ("failed", "needs_approval", 2, "unanswered", None),
                    ("current", "working", 3, "question", None),
                ],
            )
        log = self.home / "log"
        self.assertEqual(generate(self.bot, self.row, 30), "recovered")
        first, retry = map(json.loads, log.read_text().splitlines())
        self.assertNotEqual(first["pid"], retry["pid"])
        self.assertIn("session/load", first["methods"])
        self.assertEqual(
            retry["methods"], ["initialize", "session/new", "session/prompt"]
        )
        self.assertEqual(retry["config"], DEVIN_CONFIG)
        self.assertEqual(retry["config_path"], retry["xdg"] + "/devin/config.json")
        self.assertNotEqual(first["xdg"], retry["xdg"])
        self.assertNotEqual(first["cwd"], retry["cwd"])
        self.assertIn("small limits", first["prompt"])
        self.assertIn("No tools", retry["prompt"])
        self.assertIn("earlier question\nReply: earlier answer", retry["prompt"])
        self.assertTrue(retry["prompt"].endswith("Latest message:\nquestion"))
        self.assertNotIn("unanswered", retry["prompt"])
        self.assertNotIn("discard", retry["prompt"])
        self.assertIsNone(Conversation(self.bot, self.row).session)

        log.unlink()
        (self.home / "fail").touch()
        tool = Mock(side_effect=[{"messages": [self.row]}, {}, {}])
        poll(
            {"adapter_timeout_s": 30, "max_reply_bytes": 1000},
            Mock(once=True, interval=5),
            self.bot,
            tool,
        )
        self.assertEqual(tool.call_args.kwargs["status"], "needs_approval")
        self.assertEqual(
            tool.call_args.kwargs["note"],
            "adapter blocked Devin tool (execute); retry failed",
        )
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertIsNone(Conversation(self.bot, self.row).session)

    def test_config_failure(self):
        with patch("conduit_dev_bridge.adapters.invoke") as invoke:
            for content in ("invalid", "[]", '{"permissions":{"deny":null}}'):
                self.source.write_text(content)
                with self.assertRaises(MemoryPolicyError):
                    generate(self.bot, self.row, 5)
            self.source.unlink()
            self.source.mkdir()
            with self.assertRaises(MemoryPolicyError):
                generate(self.bot, self.row, 5)
            invoke.assert_not_called()

    def test_paths(self):
        for call in (
            {"kind": "read", "toolCallId": "id", "status": "pending"},
            {"kind": "read", "rawInput": {"line": "1"}},
            {"title": "ls", "rawInput": {"unfamiliar": [{"target": "../other"}]}},
            {"title": "Read ~/.claude/projects/chat.jsonl"},
            {"title": "Read ~/cfg/devin/MCP_CONFIG.JSON"},
            {"title": "Read ./STATE/notes"},
        ):
            self.assertFalse(
                permits(
                    {"toolCall": call},
                    [],
                    self.memory.cwd,
                    [self.memory.cwd / "state"],
                ),
                call,
            )

    def test_read_notifications(self):
        def prompt(*updates):
            self.memory.session = "existing"
            messages = [{"id": i, "result": {}} for i in (1, 2, 4)]
            messages.extend(
                {"method": "session/update", "params": {"update": u}} for u in updates
            )
            messages.append({"id": 5, "result": {"stopReason": "end_turn"}})
            proc = Mock(stdout=map(json.dumps, messages))
            return acp(proc, "question", str(self.memory.cwd), False, 0, self.memory)

        def read(path):
            return {
                "sessionUpdate": "tool_call",
                "toolCallId": "r",
                "kind": "read",
                "title": "Read file",
                "rawInput": {"file_path": str(path)},
                "locations": [{"path": str(path)}],
                "_meta": {"cognition.ai/inferenceToolName": "read"},
            }

        memory = read(self.home / ".local/share/devin/memory/README.md")
        outside = read(self.home / ".local/share/devin/cli/canary.txt")
        reply = {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "ok"},
        }
        rejected = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "r",
            "status": "failed",
            "content": [
                {"type": "content", "content": {"type": "text", "text": "rejected"}}
            ],
        }
        denied = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-...#...",
            "status": "failed",
            "content": [
                {
                    "type": "content",
                    "content": {
                        "type": "text",
                        "text": (
                            "Read access to '/home/user/.local/share/devin/cli/canary.txt' "
                            "was denied by a deny rule in the user settings. The user can "
                            "change this by editing their permission settings."
                        ),
                    },
                }
            ],
            "_meta": {
                "cognition.ai/inferenceToolName": "read",
                "cognition.ai/rejected": True,
            },
        }
        canary = read("/home/user/.local/share/devin/cli/canary.txt")
        canary["toolCallId"] = denied["toolCallId"]
        for update in (denied, dict(denied, content=[])):
            with self.subTest(update=update):
                self.assertEqual(prompt(canary, update, reply), "ok")
        with self.assertRaises(MemoryPolicyError):
            prompt(canary, dict(denied, status="completed"), reply)
        self.assertEqual(prompt(memory, reply), "ok")
        with self.assertRaises(MemoryPolicyError):
            prompt(canary, dict(denied, _meta={}), reply)
        flagged = dict(rejected, _meta={"cognition.ai/rejected": True})
        self.assertEqual(prompt(outside, flagged, reply), "ok")
        for fields in (
            {"_meta": {}},
            {"_meta": {"cognition.ai/toolName": "mcp_read_resource"}},
            {"_meta": {"cognition.ai/inferenceToolName": "mcp_list_tools"}},
            {"toolName": "mcp__other__read"},
            {"server": "other"},
            {"rawInput": {"command": "private"}},
            {"rawInput": {"resource_uri": "other://private"}},
            {"_meta": {"cognition.ai/toolName": "unknown"}},
        ):
            with self.subTest(fields=fields), self.assertRaises(MemoryPolicyError):
                prompt(dict(outside, **fields), flagged, reply)
        for updates in (
            [],
            [rejected],
            [dict(rejected, rawOutput={"rejected": True})],
            [dict(rejected, error="rejected")],
            [dict(rejected, _meta={"cognition.ai/rejected": 1})],
            [dict(flagged, toolCallId="other")],
            [dict(rejected, status="completed")],
            [dict(rejected, content=[])],
            [dict(rejected, status="completed"), rejected],
        ):
            with self.subTest(updates=updates), self.assertRaises(MemoryPolicyError):
                prompt(outside, *updates, reply)

    def test_auto_approved_tool_aborts_process(self):
        exe = self.home / "agent"
        self.bot["adapter_command"] = [str(exe)]
        for call in (
            {"kind": "execute", "title": "private command"},
            {"kind": "read", "rawInput": {"path": "/etc/private"}},
            {"title": "mcp__gbrain__unknown"},
            {"title": "mcp__other__search"},
        ):
            exe.write_text(
                "#!" + sys.executable + "\ncall=" + repr(call) + "\n" + AGENT
            )
            exe.chmod(0o700)
            with self.assertRaises(MemoryPolicyError) as error:
                generate(self.bot, self.row, 5)
            self.assertNotIn("private", str(error.exception))
            with self.assertRaises(ProcessLookupError):
                os.kill(int((self.home / "pid").read_text()), 0)


AGENT = """
import json, os, sys, time
from pathlib import Path
def emit(**msg):
    print(json.dumps(msg), flush=True)
for line in sys.stdin:
    msg=json.loads(line)
    if msg["method"]=="session/load":
        emit(method="session/update",params=dict(update=dict(sessionUpdate="tool_call",kind="execute")))
    if msg["method"]=="session/prompt" and call is None:
        emit(method="session/update",params=dict(update=dict(sessionUpdate="agent_message_chunk", content=dict(type="text",text="fresh"))))
        emit(id=msg["id"],result=dict(stopReason="end_turn"))
        continue
    if msg["method"]=="session/prompt":
        (Path.home()/"pid").write_text(str(os.getpid()))
        for update in [dict(sessionUpdate="agent_message_chunk", content=dict(type="text",text="discard")),
                       dict(sessionUpdate="tool_call",title="mcp__gbrain__query"),
                       dict(sessionUpdate="tool_call",**call)]:
            emit(method="session/update",params=dict(update=update))
        time.sleep(20)
    emit(id=msg["id"],result=dict(sessionId="id"))
"""

RETRY_AGENT = """
import json, os, sys
from pathlib import Path
methods = []
config = Path(sys.argv[sys.argv.index("--config")+1])
def emit(**msg):
    print(json.dumps(msg), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    methods.append(msg["method"])
    if msg["method"] != "session/prompt":
        emit(id=msg["id"], result=dict(sessionId="new"))
        continue
    with (Path.home()/"log").open("a") as log:
        print(json.dumps(dict(pid=os.getpid(), cwd=os.getcwd(), methods=methods,
            config_path=str(config), config=json.loads(config.read_text()),
            xdg=os.environ["XDG_CONFIG_HOME"], prompt=msg["params"]["prompt"][0]["text"])), file=log)
    memory = "session/set_mode" in methods
    if not memory and (Path.home()/"fail").exists():
        sys.exit(1)
    if not memory and (Path.home()/"completed").exists():
        emit(method="session/update", params=dict(update=dict(
            sessionUpdate="tool_call", kind="read", toolCallId="read-1", status="completed")))
    if not memory and (Path.home()/"rejected").exists():
        emit(method="session/update", params=dict(update=dict(
            sessionUpdate="tool_call", kind="execute", toolCallId="exec-1")))
        emit(id=42, method="session/request_permission", params=dict(options=[
            dict(kind="allow_once", optionId="yes"), dict(kind="reject_once", optionId="no")]))
        assert json.loads(next(sys.stdin))["result"]["outcome"]["optionId"] == "no"
        emit(method="session/update", params=dict(update=dict(
            sessionUpdate="tool_call_update", toolCallId="exec-1", status="failed",
            _meta={"cognition.ai/rejected": True})))
    emit(method="session/update",params=dict(update=dict(sessionUpdate="agent_message_chunk",
        content=dict(type="text",text="discard" if memory else "recovered"))))
    if memory:
        emit(method="session/update",params=dict(update=dict(sessionUpdate="tool_call",kind="execute")))
    emit(id=msg["id"],result=dict(stopReason="end_turn"))
"""
