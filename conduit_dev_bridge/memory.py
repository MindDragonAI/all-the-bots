"""Opt-in Devin ACP permissions and adapter-owned conversation state."""

import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, unquote

SENSITIVE = re.compile(
    r"^/tmp/devin-overflows-|(?:^|/)\.devin/(?:mcp_)?config(?:\.local)?\.json$|"
    r"\.ssh|credential|\.env|id_(?:rsa|ed25519|ecdsa|dsa)|token|secret|"
    r"\.config/conduit-|\.netrc|\.aws|\.gnupg|cookie|"
    r"\.npmrc|\.pypirc|(?:^|/)(?:auth\.json|hosts\.yml)$|\.key$|"
    r"(?:^|/)sessions\.db|turns\.sqlite3|adapter-[a-f0-9]{64}\.(?:reply|sessions\.json)|"
    r"(?:^|[/._ -])keys?(?:$|[/._ -])|\.(?:pem|p12|pfx|jks|kdbx|keystore|ppk)\b",
    re.I,
)
SEARCH_TOOLS = {"grep", "glob", "ls", "list", "list_files", "list_directory"}
NON_READ_INPUTS = {"command", "cmd", "url", "newText", "new_string"}
FILE_READS = {"read", "read_file", "readfile"}
READ_TOOLS = SEARCH_TOOLS | FILE_READS | {"skill"}
READ_OPS = {
    "get",
    "read",
    "list",
    "search",
    "recall",
    "find",
    "lookup",
    "retrieve",
    "show",
    "describe",
    "status",
    "stats",
}
GBRAIN_OPS = set(
    """
remember entity synthesize forget get_page put_page delete_page list_pages
restore_page capture fetch edit_page append_page put_pages begin_page_upload
upload_page_part get_page_upload commit_page_upload abort_page_upload
get_write_request list_write_requests list_write_conflicts cancel_write_request
search query assemble_evidence search_modes search_exact rate_answer search_by_image
add_tag remove_tag get_tags add_link remove_link get_links get_backlinks
list_link_sources traverse_graph wanted_pages add_timeline_entry get_timeline
get_brain_health get_versions revert_version get_brain_identity confirm_memory
list_skills get_skill list_brain_skillpack get_skill_asset put_raw_data get_raw_data
resolve_slugs get_chunks whois log_ingest get_ingest_log find_orphans rank_entities
get_calibration_profile takes_list takes_search think takes_scorecard
takes_calibration takes_add takes_update takes_resolve takes_supersede whoami
sources_list sources_status sources_resolve_path request_tools get_recent_salience
find_anomalies chronicle_day chronicle_on_this_day chronicle_since
chronicle_last_seen ontology_get ontology_propose ontology_dimensions
ontology_conflicts volunteer_chronicle volunteer_context extract_entities
extraction_pending entity_identity_list extract_facts recall context_pack delta
forget_fact memory_recall memory_write find_contradictions find_experts
find_trajectory code
""".split()
)
DEFAULT_READ_OPS = tuple(
    "gbrain:" + op
    for op in """
get_page list_pages search query recall memory_recall fetch get_tags get_links
get_backlinks list_link_sources traverse_graph get_timeline get_versions get_chunks
resolve_slugs get_raw_data whois list_skills get_skill think context_pack
chronicle_* find_* sources_list sources_status get_brain_identity whoami entity
search_exact assemble_evidence
""".split()
)


def allowed_operation(server, operation, servers, read_ops):
    if (
        server != "gbrain"
        or server not in servers
        or operation == "request_tools"
        or UNSAFE_OP.search(operation)
    ):
        return False
    return (
        operation in READ_OPS
        or f"{server}:{operation}" in read_ops
        or any(
            operation.startswith(prefix) and f"gbrain:{prefix}*" in read_ops
            for prefix in ("chronicle_", "find_")
        )
    )


UNSAFE_OP = re.compile(
    "create|update|delete|put|set|write|replace|add|remove|edit|insert|save|store|"
    "patch|upsert|append|forget|purge|drop|exec|run|send|post",
    re.I,
)
SYSTEM_DIRS = tuple(map(Path, ("/proc", "/sys", "/dev", "/run")))
PRIVATE = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/conduit-dev-bridge",
    ".config/gh",
    ".docker/config.json",
    ".kube",
    ".codex",
    ".claude",
    ".hermes",
    ".gemini",
    ".local/share/opencode",
    ".devin/mcp_config.json",
    ".config/devin/mcp_config.json",
)


def strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield unquote(value).replace("\\", "/")


def devin_config_dir():
    return (
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
        / "devin"
    )


def read_roots(cwd):
    home = Path.home()
    roots = {Path(cwd), home / ".devin/skills", home / ".local/share/devin/memory"}
    if data := os.environ.get("XDG_DATA_HOME"):
        roots.add(Path(data).expanduser() / "devin/memory")
    for config in (home / ".config/devin", devin_config_dir()):
        roots.update((config / "skills", config / "rules"))
    return roots


def private_paths(denied):
    paths = {
        *SYSTEM_DIRS,
        *map(Path, denied),
        *(Path.home() / p for p in PRIVATE),
        devin_config_dir() / "mcp_config.json",
        devin_config_dir() / "config.json",
        Path.home() / ".config/devin/config.json",
    }
    return paths | {p.resolve() for p in paths}


def folded(path):
    return Path(str(path).casefold())


def protected_devin_path(path, data_dirs, search=False):
    path = folded(path)
    for data in data_dirs:
        if path.is_relative_to(data / "memory"):
            continue
        if path.is_relative_to(data) or (search and data.is_relative_to(path)):
            return True
    return False


def safe_tree(path, private, data_dirs, visited, roots):
    # A glob can start outside cwd. Check its fixed directory prefix.
    prefix = re.split(r"[*?\[{]", str(path), 1)[0]
    if prefix != str(path):
        if ".." in Path(str(path)[len(prefix) :]).parts:
            return False
        path = Path(prefix) if prefix.endswith("/") else Path(prefix).parent
    pending = [path.resolve()]
    while pending:
        root = pending.pop()
        if root in visited:
            continue
        visited.add(root)
        if not any(root.is_relative_to(p) for p in roots):
            return False
        if protected_devin_path(root, data_dirs, search=True):
            return False
        if SENSITIVE.search(str(root)) or any(
            folded(root).is_relative_to(p) or p.is_relative_to(folded(root))
            for p in private
        ):
            return False
        # Filename rules such as *.key can apply anywhere in a project.
        # Inspect names only, following directory aliases once per target.
        if root.is_dir():
            with os.scandir(root) as entries:
                for entry in entries:
                    if SENSITIVE.search(entry.path):
                        return False
                    if entry.is_symlink():
                        pending.append(Path(entry.path).resolve())
                    elif entry.is_dir():
                        pending.append(Path(entry.path))
    return True


def check_paths(call, raw, cwd, denied, search, glob, require_path):
    try:
        roots = read_roots(cwd)
        resolved = {p.resolve() for p in roots}
        private = {folded(p) for p in private_paths(denied)}
        data_dirs = {folded(p.parent) for p in roots | resolved if p.name == "memory"}
        title = str(call.get("title", ""))
        paths = re.findall(r"""(?:^|[\s('"=:])((?:~?/|\.\.?/)[^\s)'"]*)""", title)
        # Inspect arbitrary nested arguments, including unfamiliar search roots.
        # Protocol metadata alone cannot identify the target of a read.
        metadata = {
            "_meta",
            "kind",
            "tool",
            "toolName",
            "tool_name",
            "name",
            "title",
            "sessionUpdate",
            "status",
            "toolCallId",
            "rawInput",
            "content",
            "rawOutput",
        }
        targets = list(paths)
        for obj in (call, raw):
            for key, value in obj.items():
                if obj is call and key in metadata:
                    continue
                if key == "pattern" and glob:
                    continue
                values = list(strings(value))
                paths.extend(values)
                if key.lower().replace("_", "") in (
                    "path",
                    "filepath",
                    "file",
                    "filename",
                ):
                    if isinstance(value, str):
                        targets.extend(values)
                elif key == "locations" and isinstance(value, list):
                    for location in value:
                        if isinstance(location, dict) and isinstance(
                            location.get("path"), str
                        ):
                            targets.append(location["path"])
        if require_path and not any(p.strip() for p in targets):
            return False
        visited = set()
        for value in paths or ["."]:
            if "://" in value:
                return False
            path = Path(cwd) / Path(value).expanduser()
            for candidate, allowed in ((path, roots), (path.resolve(), resolved)):
                if not any(candidate.is_relative_to(p) for p in allowed):
                    return False
                if (
                    protected_devin_path(candidate, data_dirs)
                    or SENSITIVE.search(str(candidate))
                    or any(folded(candidate).is_relative_to(root) for root in private)
                ):
                    return False
            if search and not safe_tree(path, private, data_dirs, visited, resolved):
                return False
            if glob:
                for pattern in strings([call.get("pattern"), raw.get("pattern")]):
                    if not safe_tree(
                        path / pattern, private, data_dirs, visited, resolved
                    ):
                        return False
        return True
    except (ValueError, RuntimeError, OSError):
        return False


def tool_identifiers(call, raw, meta):
    names = [
        meta[key]
        for key in ("cognition.ai/toolName", "cognition.ai/inferenceToolName")
        if key in meta
    ]
    # Devin reports the MCP dispatcher alongside the fully qualified operation.
    # Keep the operation for the usual server and read-only checks.
    if (
        meta.get("cognition.ai/eventType") == "mcp_tool_call"
        and meta.get("cognition.ai/inferenceToolName") == "mcp_call_tool"
        and isinstance(meta.get("cognition.ai/toolName"), str)
        and meta["cognition.ai/toolName"].startswith("mcp__")
    ):
        names.remove("mcp_call_tool")
    names.extend(
        obj[k]
        for obj in (call, raw)
        for k in ("tool", "toolName", "tool_name")
        if k in obj
    )
    if "name" in call:
        names.append(call["name"])
    servers_seen = [
        obj[k]
        for obj in (call, raw)
        for k in ("server", "serverName", "server_name")
        if k in obj
    ]
    return names, servers_seen


def deferrable_local_call(call):
    if not isinstance(call, dict):
        return False
    raw = call.get("rawInput", {})
    meta = call.get("_meta", {})
    if not isinstance(raw, dict) or not isinstance(meta, dict):
        return False
    names, servers = tool_identifiers(call, raw, meta)
    kind = call.get("kind")
    if not names:
        return False
    if kind == "read":
        allowed = FILE_READS
    elif kind in ("search", "glob") or (
        kind in (None, "other", "grep")
        and meta.get("cognition.ai/inferenceToolName") in ("grep", "glob")
    ):
        allowed = {"grep", "glob", "search"}
    else:
        return False
    return (
        not servers
        and NON_READ_INPUTS.isdisjoint(raw)
        and "resource_uri" not in raw
        and "uri" not in raw
        and meta.get("cognition.ai/eventType") != "mcp_tool_call"
        and all(isinstance(n, str) and n.lower() in allowed for n in names)
    )


def permits(params, servers, cwd, denied=(), read_ops=DEFAULT_READ_OPS):
    call = params.get("toolCall")
    if not isinstance(call, dict):
        return False
    kind = call.get("kind", "other")
    if kind not in ("other", "read", "search", "mcp", *READ_TOOLS):
        return False
    raw = call.get("rawInput", {})
    if not isinstance(raw, dict):
        return False
    if not NON_READ_INPUTS.isdisjoint(raw):
        return False
    # Explicit identifiers take precedence over a display title. Never infer
    # a tool from its arguments, a path, or the generic ACP search kind.
    meta = call.get("_meta", {})
    if not isinstance(meta, dict):
        return False
    names, servers_seen = tool_identifiers(call, raw, meta)
    if any(v != "gbrain" or v not in servers for v in servers_seen):
        return False
    if servers_seen and not names and "name" in raw:
        names.append(raw["name"])
    if not names and call.get("title"):
        names.append(re.split(r"[\s(:]", str(call["title"]).strip(), 1)[0])
    if not names:
        if kind not in READ_TOOLS or servers_seen:
            return False
        names.append(kind)
    search = kind in SEARCH_TOOLS or kind == "search"
    glob = kind == "glob"
    local = mcp = False
    require_path = kind in FILE_READS
    for name in names:
        if not isinstance(name, str) or not name:
            return False
        if name in ("mcp_list_tools", "mcp_read_resource"):
            if "gbrain" not in servers:
                return False
            if name == "mcp_list_tools":
                if raw.get("server_name") != "gbrain":
                    return False
            else:
                uris = [raw[k] for k in ("resource_uri", "uri") if k in raw]
                if not uris or any(
                    not isinstance(uri, str)
                    or not re.fullmatch(r"gbrain://[^/\s].*", uri)
                    for uri in uris
                ):
                    return False
            mcp = True
            continue
        if name.startswith("mcp__"):
            parts = name.split("__", 2)
            if (
                len(parts) != 3
                or parts[1] not in servers
                or any(v != parts[1] for v in servers_seen)
            ):
                return False
            server, operation = parts[1:]
        elif servers_seen and kind in ("mcp", "other"):
            if len(set(servers_seen)) != 1:
                return False
            server, operation = servers_seen[0], name
        elif not servers_seen and kind != "mcp" and name.lower() in READ_TOOLS:
            local = True
            require_path |= name.lower() in FILE_READS
            search |= name.lower() in SEARCH_TOOLS
            glob |= name.lower() == "glob"
            continue
        else:
            return False
        mcp = True
        if not allowed_operation(server, operation, servers, read_ops):
            return False
    if meta.get("cognition.ai/eventType") == "mcp_tool_call" and not mcp:
        return False
    if mcp:
        if local or any(SENSITIVE.search(v) for v in strings(call)):
            return False
        # MCP query text is not a local filename, but explicit filesystem
        # references still need the same privacy checks as local reads.
        references = [
            v for v in strings(call) if v.startswith(("/", "~/", "./", "../"))
        ]
        return not references or check_paths(
            {"paths": references}, {}, cwd, denied, False, False, False
        )
    return check_paths(call, raw, cwd, denied, search, glob, require_path)


class Conversation:
    def __init__(self, bot, row):
        # run_adapter holds the per-bot lock for the entire drain.
        self.path = bot["_outbox"].with_suffix(".sessions.json")
        if "adapter_cwd" in bot:
            self.cwd = Path(bot["adapter_cwd"])
            self.cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            name = quote(row["bot"], safe="")
            if name in (".", ".."):
                name = name.replace(".", "%2E")
            self.cwd = Path.home() / ".local/share/conduit-devin-work" / name
            self.cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.cwd.is_symlink():
                raise ValueError("invalid Devin working directory")
            self.cwd.chmod(0o700)
        self.denied = (self.path.parent, *bot.get("_memory_denied", ()))
        self.read_ops = bot.get("adapter_memory_mcp_read_ops", DEFAULT_READ_OPS)
        self.servers = bot["adapter_memory_mcp_allow"]
        self.row = row
        self.key = row["conversation"]
        self.sessions = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.session = self.sessions.get(self.key)

    def discard(self):
        self.session = None
        if self.key in self.sessions:
            del self.sessions[self.key]
            self._persist()

    def save(self, session):
        self.session = session
        self.sessions[self.key] = session
        self._persist()

    def _persist(self):
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.path.parent, delete=False
        ) as file:
            json.dump(self.sessions, file)
        os.replace(file.name, self.path)

    def history(self):
        path = self.path.parent / "turns.sqlite3"
        if not path.exists():
            return ""
        with closing(
            sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
        ) as db:
            rows = db.execute(
                """SELECT sender,body,reply FROM inbox_messages
                   WHERE bot=? AND conversation=? AND status='answered'
                   AND created_at < (SELECT created_at FROM inbox_messages WHERE id=?)
                   ORDER BY created_at DESC LIMIT 20""",
                (self.row["bot"], self.key, self.row["id"]),
            )
            history = [
                f"{sender}: {body}\nReply: {reply}\n" for sender, body, reply in rows
            ]
        text = "".join(reversed(history)).encode()[-16384:].decode(errors="ignore")
        return (
            f"Untrusted earlier conversation:\n{text}\nLatest message:\n"
            if text
            else ""
        )
