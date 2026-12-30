"""Devin memory policy, including tools that bypass permission requests."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from conduit_dev_bridge.adapters import acp, generate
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
        overflow = self.home / "devin-overflows-1000"
        overflow.mkdir()
        with patch("conduit_dev_bridge.memory.OVERFLOW", overflow):
            with generated_config(self.memory) as config:
                deny = json.loads(config.read_text())["permissions"]["deny"]
                self.assertNotIn(f"Read({overflow}/**)", deny)
            (overflow / "alias").symlink_to(self.home / "other")
            for path, expected in (
                (overflow / "output", True),
                (overflow / "alias", False),
                (self.home / "devin-overflows-1001/output", False),
            ):
                self.assertEqual(
                    permits(
                        {
                            "toolCall": {
                                "kind": "read",
                                "rawInput": {"file_path": str(path)},
                            }
                        },
                        [],
                        self.memory.cwd,
                    ),
                    expected,
                )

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
