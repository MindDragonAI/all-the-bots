"""Per-invocation Devin policy for the opt-in memory adapter."""

import json
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .memory import (
    GBRAIN_OPS,
    allowed_operation,
    devin_config_dir,
    private_paths,
    read_roots,
)

DISABLED_IMPORTS = {
    "agents_standard": False,
    "cursor": False,
    "windsurf": False,
    "claude": False,
    "copilot": False,
    "codex": False,
    "kiro": False,
    "opencode": False,
    "zed": False,
    "cloud": False,
}


class MemoryPolicyError(ValueError):
    """Fixed, non-sensitive failure safe to display in the inbox."""


def project_configs(cwd):
    for name in (
        "config.json",
        "mcp_config.json",
        "config.local.json",
        "mcp_config.local.json",
    ):
        yield cwd / ".devin" / name


def read_denials(memory):
    # Deny wins over allow. Descend only through ancestors of readable roots.
    roots = read_roots(memory.cwd)
    roots |= {p.resolve() for p in roots}
    ancestors = {parent for root in roots for parent in root.parents}
    private = private_paths((*memory.denied, *project_configs(memory.cwd)))
    blocked = private.copy()
    for parent in ancestors:
        if any(parent.is_relative_to(root) for root in roots):
            continue
        # Even bare ancestor denies can block readable descendants. The ACP
        # guard checks new siblings created after this snapshot.
        try:
            children = list(parent.iterdir())
        except FileNotFoundError:
            continue
        blocked.update(p for p in children if p not in ancestors and p not in roots)
    for path in sorted(blocked):
        # Literal glob characters could broaden a deny to readable siblings.
        if any(c in str(path) for c in "*?[]{}\\"):
            if path not in private:
                # The runtime guard covers siblings we cannot deny literally.
                continue
            raise MemoryPolicyError(
                "cannot safely deny a path containing glob characters in memory mode"
            )
        yield f"Read({path})"
        yield f"Read({path}/**)"


def load_object(path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return default
    if not isinstance(data, dict):
        raise ValueError
    return data


def mcp_denials(memory, config):
    servers = {"context", *memory.servers}
    paths = (
        devin_config_dir() / "mcp_config.json",
        Path.home() / ".devin/mcp_config.json",
        *project_configs(memory.cwd),
    )
    for source in (config, *(load_object(path, {}) for path in paths)):
        for key in ("mcpServers", "mcp_servers"):
            mapping = source.get(key, {})
            if not isinstance(mapping, dict):
                raise ValueError
            servers.update(mapping)
    for server in sorted(servers):
        if server != "gbrain" or server not in memory.servers:
            if not re.fullmatch(r"[\w.-]+", server):
                raise ValueError
            yield f"mcp__{server}__*"
    for op in sorted(GBRAIN_OPS):
        if not allowed_operation("gbrain", op, memory.servers, memory.read_ops):
            yield f"mcp__gbrain__{op}"


@contextmanager
def generated_config(memory):
    try:
        config = load_object(devin_config_dir() / "config.json", {"version": 1})
        permissions = config.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            raise ValueError
        deny = permissions.setdefault("deny", [])
        if not isinstance(deny, list) or not all(isinstance(v, str) for v in deny):
            raise ValueError
        config["read_config_from"] = DISABLED_IMPORTS
        config["local_tools_approval_mode"] = "normal"
        deny.extend(
            [
                "exec",
                "write",
                "edit",
                "notebook_edit",
                "notebook_read",
                "Write(/**)",
                "Write(~/**)",
                "webfetch",
                "fetch",
                "web_search",
                "browser",
                "browser_preview",
                "run_subagent",
                "read_subagent",
                "request_scope",
                "Read(/tmp/devin-overflows-*/**)",
                "grep",
                "glob",
            ]
        )
        deny.extend(read_denials(memory))
        deny.extend(mcp_denials(memory, config))
    except MemoryPolicyError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise MemoryPolicyError(
            "could not load Devin configuration or apply memory limits"
        ) from exc

    with tempfile.TemporaryDirectory(dir=memory.path.parent) as directory:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=directory, suffix=".json", delete=False
        ) as file:
            json.dump(config, file)
        yield Path(file.name)
