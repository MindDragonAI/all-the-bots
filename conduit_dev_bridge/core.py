"""Configuration and request classification."""

import ipaddress
import json
import math
import os
import re
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .memory import DEFAULT_READ_OPS

DEFAULT_HELPERS = [
    r"^\s*You name chat sessions\.",
    r"^\s*(?:please )?(?:generate|create|write|suggest|provide) (?:\w+ ){0,4}title"
    r"(?: for (?:this|the|our) (?:chat|conversation|session)\b|[.!:]?\s*$)",
    r"^\s*(?:summary of (?:this|the) (?:chat|conversation|session)\b|compact (?:this|the) conversation\b)",
    r"^\s*title for (?:this|the|our) (?:chat|conversation|session)\b",
    r"^\s*(?:please )?(?:summarize|compress)\b|^\s*(?:you are a summar|compaction task\b)",
    r"^\s*(?:please )?(?:suggest|generate|provide) (?:\w+ ){0,4}follow[- ]?ups?\b",
]


class UsageError(ValueError):
    """A validation message safe to display without exposing input values."""


def read_secret(path, *, required_access=False):
    try:
        return Path(path).expanduser().read_bytes().strip() if path else b""
    except PermissionError:
        if required_access:
            raise UsageError("permission denied reading secret file") from None
        return b""
    except OSError:
        return b""


def env_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
        raise UsageError("invalid environment variable name")
    return name


def credential(cfg, key, override=None):
    name = cfg.get(key + "_env") if override is None else env_name(override)
    value = os.environ.get(name, "").strip() if name else None
    return (
        value.encode()
        if value
        else read_secret(cfg.get(key + "_file"), required_access=True)
    )


PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "fc00::/7",
    )
)
BIND_ERROR = "public connector binds are not supported; use loopback or a private network address"


def connector_scope(host):
    ip = ipaddress.ip_address(host)
    if ip.is_loopback:
        return "loopback"
    if any(ip in network for network in PRIVATE_NETWORKS):
        return "private"
    raise UsageError(BIND_ERROR)


def connector_origin(value):
    normalized = origin(value)
    host = urlsplit(normalized).hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        if (
            len(host) > 253
            or not all(re.fullmatch(label, part) for part in host.split("."))
            or re.fullmatch(r"[0-9]+|0x[0-9a-f]+", host)
            or "." in host
            and not host.endswith((".ts.net", ".local", ".lan", ".home.arpa"))
        ):
            raise UsageError("expected private connector hostname") from None
    else:
        connector_scope(host)
    return normalized


def address(value, *, connector=False):
    host, _, port = value.rpartition(":")
    host = host.removeprefix("[").removesuffix("]")
    if not host or not port.isdecimal() or not 0 <= int(port) <= 65535:
        raise UsageError("listen requires host:port")
    results = socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM)
    for _, _, _, _, addr in results:
        ip = ipaddress.ip_address(addr[0])
        if ip.is_unspecified or getattr(
            ip, "ipv4_mapped", None
        ) == ipaddress.ip_address("0.0.0.0"):
            raise UsageError("refusing wildcard listen address 0.0.0.0 or ::")
        if connector:
            connector_scope(addr[0])
    return results[0][0], results[0][4]


def url_for(addr):
    host, port = addr[:2]
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def validate_url(url, *, callback=False):
    if not isinstance(url, str) or (
        callback and re.search(r"[\x00-\x20\x7f\\?#]|\s", url)
    ):
        raise UsageError("invalid HTTP URL")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise UsageError("invalid HTTP URL") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or (callback and parsed.netloc.endswith(":"))
        or port == 0
    ):
        raise UsageError("invalid HTTP URL")


def origin(value, loopback=False):
    validate_url(value, callback=True)
    parsed = urlsplit(value)
    if parsed.path not in ("", "/"):
        raise UsageError("expected an origin without a path")
    host = parsed.hostname
    if loopback:
        try:
            if not ipaddress.ip_address(host).is_loopback or "%" in host:
                raise ValueError()
        except ValueError:
            raise UsageError("late_push requires a numeric loopback address") from None
    if ":" in host:
        host = f"[{host}]"
    if parsed.port and parsed.port != (443 if parsed.scheme == "https" else 80):
        host += f":{parsed.port}"
    return f"{parsed.scheme}://{host}"


def push_config(options):
    if (
        not isinstance(options, dict)
        or set(options) - {"enabled", "url", "profile", "key_file"}
        or type(options.get("enabled", False)) is not bool
    ):
        raise UsageError("invalid late_push")
    result = dict(options)
    if "url" in result or result.get("enabled"):
        result["url"] = origin(result.get("url"), True)
    if "key_file" in result or result.get("enabled"):
        if not isinstance(result.get("key_file"), str) or not result["key_file"]:
            raise UsageError("missing late_push key_file")
        result["key_file"] = str(Path(result["key_file"]).expanduser())
    profile = result.get("profile")
    if profile is not None and (
        not isinstance(profile, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", profile)
    ):
        raise UsageError("invalid late_push profile")
    return result


def validate_devin(argv):
    if not argv or argv[0].startswith("-") or argv[1:] not in ([], ["acp"]):
        raise UsageError(
            "Devin default mode requires adapter_command [devin] or [devin, acp]"
        )


def validate_codex(argv):
    if not argv or argv[0].startswith("-"):
        raise UsageError("invalid Codex executable")
    options = iter(argv[2:] if argv[1:2] == ["exec"] else argv[1:])
    for flag in options:
        if flag == "--oss":
            continue
        if flag not in (
            "-m",
            "--model",
            "-p",
            "--profile",
            "--local-provider",
            "--effort",
        ):
            raise UsageError("unsafe Codex adapter option")
        value = next(options, "")
        if not value or value.startswith("-"):
            raise UsageError("missing Codex adapter option value")


def load(path):
    try:
        cfg = json.loads(Path(path).expanduser().read_text())
    except FileNotFoundError:
        raise UsageError("config file not found") from None
    except json.JSONDecodeError as exc:
        raise UsageError(f"invalid JSON in config at line {exc.lineno}") from None
    if not isinstance(cfg, dict) or set(cfg) - {
        "connector_listen",
        "connector_public_url",
        "connector_allow_public_bind",
        "connector_allowed_origins",
        "connector_trusted_proxies",
        "connector_max_body_bytes",
        "connector_max_clients",
        "connector_max_connections",
        "connector_request_deadline_s",
        "events_max_subscriptions",
        "events_allow_private",
        "events_allow_loopback_for_tests",
        "bot_hops_max",
        "bot_send_per_hour",
        "conversation_open_max",
        "inbox_claim_lease_s",
        "late_push",
        "adapter_timeout_s",
        "listen",
        "state_dir",
        "api_key_file",
        "reply_token_file",
        "bots",
        "public_base_url",
        "api_key_env",
        "reply_token_env",
        "keepalive_s",
        "helper_regexes",
        "helper_patterns",
        "max_connections",
        "max_pending_chats",
        "reserved_callback_connections",
        "max_body_bytes",
        "max_reply_bytes",
        "retention_days",
        "forward_system_messages",
        "wake_on_bot_mentions",
    }:
        raise UsageError("unknown config fields, use file paths for secrets")
    for field in ("state_dir", "api_key_file", "reply_token_file"):
        if not isinstance(cfg.get(field), str) or not cfg[field]:
            raise UsageError("missing required path")
        cfg[field] = str(Path(cfg[field]).expanduser())
    for field in ("api_key_env", "reply_token_env"):
        if field in cfg:
            env_name(cfg[field])
    cfg.setdefault("listen", ["127.0.0.1:8765"])
    if not isinstance(cfg.get("listen"), list) or not cfg["listen"]:
        raise UsageError("listen must be a nonempty list")
    cfg["addresses"] = [address(v) for v in cfg["listen"]]
    if cfg.get("public_base_url") not in (None, ""):
        try:
            validate_url(cfg["public_base_url"], callback=True)
        except UsageError:
            raise UsageError("invalid public_base_url callback URL") from None
    if not isinstance(cfg.get("bots"), dict) or not cfg["bots"]:
        raise UsageError("bots must be a nonempty object")
    for field in ("connector_allow_public_bind", "events_allow_loopback_for_tests"):
        if type(cfg.setdefault(field, False)) is not bool:
            raise UsageError("invalid connector flag")
    if type(cfg.setdefault("events_allow_private", True)) is not bool:
        raise UsageError("invalid events_allow_private")
    if cfg["connector_allow_public_bind"]:
        raise UsageError(BIND_ERROR)
    explicit = "connector_listen" in cfg
    enabled = any(
        isinstance(b, dict) and b.get("delivery") == "inbox"
        for b in cfg["bots"].values()
    )
    listeners = cfg.setdefault(
        "connector_listen", ["127.0.0.1:8767"] if enabled else []
    )
    if not isinstance(listeners, list) or (explicit and not listeners):
        raise UsageError("invalid connector listeners")
    cfg["connector_addresses"] = [address(v, connector=True) for v in listeners]
    if cfg.get("connector_public_url") not in (None, ""):
        cfg["connector_public_url"] = connector_origin(cfg["connector_public_url"])
    proxies = cfg.setdefault("connector_trusted_proxies", [])
    if not isinstance(proxies, list) or not all(isinstance(v, str) for v in proxies):
        raise UsageError("invalid connector_trusted_proxies")
    try:
        cfg["connector_trusted_proxies"] = [
            str(ipaddress.ip_address(v)) for v in proxies
        ]
    except ValueError:
        raise UsageError("invalid trusted proxy address") from None
    origins = cfg.setdefault("connector_allowed_origins", [])
    if not isinstance(origins, list) or not all(isinstance(v, str) for v in origins):
        raise UsageError("invalid connector origins")
    for field, default in dict(
        connector_max_body_bytes=1 << 20,
        connector_max_clients=100,
        connector_max_connections=64,
        connector_request_deadline_s=30,
        events_max_subscriptions=10,
        bot_hops_max=4,
        bot_send_per_hour=30,
        conversation_open_max=50,
        inbox_claim_lease_s=0,
        adapter_timeout_s=600,
    ).items():
        if type(cfg.setdefault(field, default)) is not int or cfg[field] < (
            0 if field == "inbox_claim_lease_s" else 1
        ):
            raise UsageError("invalid " + field)
    if cfg["adapter_timeout_s"] < 30:
        raise UsageError("invalid adapter_timeout_s")
    push_targets = set()
    shared_push_target = False
    defaults = push_config(cfg.get("late_push", {}))
    patterns = cfg.get("helper_regexes", cfg.get("helper_patterns", DEFAULT_HELPERS))
    if not isinstance(patterns, list):
        raise UsageError("expected list of helper regexes")
    try:
        cfg["helpers"] = [re.compile(p, re.IGNORECASE) for p in patterns]
    except (TypeError, re.error):
        raise UsageError("invalid helper regex") from None
    positive(cfg.setdefault("keepalive_s", 10))
    for field, default in (
        ("max_connections", 64),
        ("max_pending_chats", 32),
        ("max_body_bytes", 4 << 20),
        ("max_reply_bytes", 64 << 10),
    ):
        if type(cfg.setdefault(field, default)) is not int or cfg[field] < 1:
            raise UsageError(f"invalid {field}")
    reserve = cfg.setdefault(
        "reserved_callback_connections", min(8, cfg["max_connections"] - 1)
    )
    if type(reserve) is not int or not 0 <= reserve < cfg["max_connections"]:
        raise UsageError("invalid reserved_callback_connections")
    if "retention_days" in cfg:
        positive(cfg["retention_days"])
    for field in ("forward_system_messages", "wake_on_bot_mentions"):
        if type(cfg.setdefault(field, False)) is not bool:
            raise UsageError(f"invalid {field}")
    for name, bot in cfg["bots"].items():
        if (
            not name
            or not isinstance(bot, dict)
            or set(bot)
            - {
                "delivery",
                "ignore_groups",
                "adapter",
                "connector_token_file",
                "connector_token_env",
                "inbox_wait_direct_s",
                "inbox_wait_group_s",
                "adapter_memory_mode",
                "adapter_memory_mcp_allow",
                "adapter_memory_mcp_read_ops",
                "adapter_cwd",
                "adapter_env",
                "adapter_text_fallback",
                "adapter_command",
                "late_push",
                "adapter_inherit_data_home",
                "adapter_isolate_data_home",
                "adapter_allow_writes",
                "display_name",
                "handles",
                "reply_token_env_var",
                "reply_token_file",
                "reply_token_env",
                "wake_on_bot_mentions",
                "webhook_url",
                "webhook_secret_file",
                "timeout_direct_s",
                "timeout_group_s",
                "history_messages",
            }
        ):
            raise UsageError("invalid bot configuration")
        if (
            type(bot.setdefault("wake_on_bot_mentions", cfg["wake_on_bot_mentions"]))
            is not bool
        ):
            raise UsageError("invalid wake_on_bot_mentions")
        if "reply_token_file" in bot and not (
            isinstance(bot["reply_token_file"], str) and bot["reply_token_file"]
        ):
            raise UsageError("invalid reply_token_file")
        if "reply_token_env" in bot:
            env_name(bot["reply_token_env"])
        if "reply_token_env_var" in bot:
            env_name(bot["reply_token_env_var"])
        if type(bot.setdefault("ignore_groups", False)) is not bool:
            raise UsageError("invalid ignore_groups")
        if bot.setdefault("delivery", "webhook") not in (
            "webhook",
            "inbox",
        ) or bot.setdefault("adapter", "pull") not in (
            "pull",
            "events",
            "claude-code",
            "devin",
            "codex",
            "command",
        ):
            raise UsageError("invalid delivery or adapter")
        if "connector_token_file" in bot and not (
            isinstance(bot["connector_token_file"], str) and bot["connector_token_file"]
        ):
            raise UsageError("invalid connector_token_file")
        if "connector_token_env" in bot:
            env_name(bot["connector_token_env"])
        if type(
            bot.setdefault("adapter_text_fallback", False)
        ) is not bool or not isinstance(bot.setdefault("adapter_env", {}), dict):
            raise UsageError("invalid adapter options")
        for variable in bot["adapter_env"]:
            env_name(variable)
        if "adapter_command" in bot and not (
            isinstance(bot["adapter_command"], list)
            and bot["adapter_command"]
            and all(isinstance(v, str) and v for v in bot["adapter_command"])
        ):
            raise UsageError("invalid adapter command")
        if bot["adapter"] == "claude-code" and any(
            v.split("=")[0] == "--dangerously-skip-permissions"
            for v in bot.get("adapter_command", [])
        ):
            raise UsageError("unsafe Claude adapter option")
        if type(bot.setdefault("adapter_allow_writes", False)) is not bool:
            raise UsageError("invalid adapter_allow_writes")
        if bot["adapter"] == "command" and not bot.get("adapter_command"):
            raise UsageError("command adapter requires adapter_command")
        if bot["adapter"] == "codex":
            validate_codex(bot.get("adapter_command", ["codex"]))
        for option in ("adapter_inherit_data_home", "adapter_isolate_data_home"):
            if option in bot and type(bot[option]) is not bool:
                raise UsageError("invalid " + option)
        for option, default in (
            ("inbox_wait_direct_s", 120),
            ("inbox_wait_group_s", 300),
        ):
            if option in bot or bot["delivery"] == "inbox":
                wait = bot.setdefault(option, default)
                if (
                    bot["delivery"] != "inbox"
                    or type(wait) not in (int, float)
                    or not 0 <= wait <= 1500
                ):
                    raise UsageError("invalid " + option)
        if any(
            k in bot
            for k in (
                "adapter_memory_mode",
                "adapter_memory_mcp_allow",
                "adapter_memory_mcp_read_ops",
                "adapter_cwd",
            )
        ):
            if bot["adapter"] != "devin" or bot["delivery"] != "inbox":
                raise UsageError("memory settings require a Devin inbox adapter")
        if bot["adapter"] == "devin":
            memory = bot.setdefault("adapter_memory_mode", False)
            if (
                type(memory) is not bool
                or memory
                and (
                    bot["adapter_allow_writes"]
                    or bot["adapter_text_fallback"]
                    or bot.get(
                        "adapter_isolate_data_home",
                        not bot.get("adapter_inherit_data_home", True),
                    )
                )
            ):
                raise UsageError(
                    "invalid adapter_memory_mode or incompatible adapter settings"
                )
            servers = bot.setdefault("adapter_memory_mcp_allow", ["gbrain"])
            if not isinstance(servers, list) or not all(
                isinstance(v, str) and re.fullmatch(r"[\w.-]+", v) and "__" not in v
                for v in servers
            ):
                raise UsageError("invalid adapter_memory_mcp_allow")
            ops = bot.setdefault(
                "adapter_memory_mcp_read_ops", list(DEFAULT_READ_OPS) if memory else []
            )
            if not isinstance(ops, list) or not all(
                isinstance(v, str)
                and (v in DEFAULT_READ_OPS or re.fullmatch(r"[\w.-]+:[\w.-]+", v))
                and "__" not in v.split(":")[0]
                for v in ops
            ):
                raise UsageError("invalid adapter_memory_mcp_read_ops")
            if "adapter_cwd" in bot and not (
                isinstance(bot["adapter_cwd"], str)
                and os.path.isabs(bot["adapter_cwd"])
                and "\x00" not in bot["adapter_cwd"]
            ):
                raise UsageError("invalid adapter_cwd")
        if bot["adapter"] == "devin" and not bot["adapter_allow_writes"]:
            validate_devin(bot.get("adapter_command", ["devin"]))
        if not isinstance(bot.get("late_push", {}), dict):
            raise UsageError("invalid late_push")
        bot["late_push"] = push_config(defaults | bot.get("late_push", {}))
        push = bot["late_push"]
        if bot["delivery"] == "inbox" and push.get("enabled"):
            target = push["url"], push.get("profile")
            if target in push_targets:
                shared_push_target = True
            push_targets.add(target)
        bot.setdefault("display_name", name)
        bot.setdefault("webhook_url", "")
        bot.setdefault("webhook_secret_file", "")
        if not all(
            isinstance(bot[k], str)
            for k in ("display_name", "webhook_url", "webhook_secret_file")
        ):
            raise UsageError("invalid bot fields")
        if bot["webhook_url"]:
            validate_url(bot["webhook_url"])
        handles = bot.setdefault("handles", [name])
        if (
            not isinstance(handles, list)
            or not handles
            or not all(isinstance(h, str) and h.strip("@") for h in handles)
        ):
            raise UsageError("invalid handles")
        positive(bot.setdefault("timeout_direct_s", 180))
        positive(bot.setdefault("timeout_group_s", 540))
        if (
            type(bot.setdefault("history_messages", 30)) is not int
            or bot["history_messages"] < 0
        ):
            raise UsageError("invalid history_messages")
    memory_bots = [
        bot
        for bot in cfg["bots"].values()
        if bot["adapter"] == "devin" and bot["adapter_memory_mode"]
    ]
    if memory_bots:
        denied = memory_denied_paths(path, cfg)
        for bot in memory_bots:
            bot["_memory_denied"] = denied
    if shared_push_target:
        print(
            "Warning: multiple inbox bots share a late_push URL and profile",
            file=sys.stderr,
        )
    return cfg


def memory_denied_paths(path, cfg):
    config = Path(path).expanduser().absolute()
    home = Path.home().resolve()
    denied = {Path(cfg["state_dir"]).absolute(), config.resolve()}
    for parent in (config.parent, config.resolve().parent):
        if parent.resolve() != home:
            denied.add(parent)

    for scope in (cfg, *cfg["bots"].values()):
        for field in ("api_key", "reply_token", "connector_token", "webhook_secret"):
            if value := scope.get(field + "_file"):
                denied.add(Path(value).expanduser().resolve())
            if variable := scope.get(field + "_env"):
                value = os.environ.get(variable, "").strip()
                # Environment credentials can also be literal tokens.
                if value:
                    try:
                        candidate = Path(value).expanduser()
                        if candidate.is_absolute() or candidate.is_file():
                            denied.add(candidate.resolve())
                    except (OSError, RuntimeError):
                        pass
        if key := scope.get("late_push", {}).get("key_file"):
            denied.add(Path(key).expanduser().resolve())
    return tuple(denied)


def positive(n):
    if type(n) not in (int, float) or not math.isfinite(n) or n <= 0:
        raise UsageError("intervals must be positive")


# Match the last closing delimiter on the header line, even in quoted room names.
HEADER = re.compile(
    r'(?m)^\[Discussion:\s*"([^\n]*)"\]\s*You are @([\w.-]+)', re.IGNORECASE
)
NEW_MESSAGES = "new messages in this thread since your last turn"
DISCUSSION_MARKERS = (
    "[discussion:",
    "rules for this discussion:",
    "one participant with",
    "the lead of this room",
    NEW_MESSAGES,
)
IDENTITY = re.compile(r"\bYou are @([\w.-]+)", re.IGNORECASE)
LEAD = re.compile(r",\s*the lead of this room\.", re.IGNORECASE)
ROUTING_MESSAGE = re.compile(r"The message \(from the user\):", re.IGNORECASE)
BLOCK = re.compile(
    r"New messages in this thread since your last turn\s*\(oldest first\):(.*)Rules for this Discussion:(.*)",
    re.IGNORECASE | re.DOTALL,
)
REQUIRED = re.compile(
    r"^\s*-\s*(The user directly addressed you|The room picked you to answer|The room lead @\S+ gave the user['’]s message to you|The scheduled job .*?addressed you)",
    re.IGNORECASE | re.MULTILINE,
)


def text_part(part):
    return (
        isinstance(part, dict)
        and part.get("type") in (None, "text", "input_text")
        and isinstance(part.get("text"), str)
    )


def content(message):
    value = message.get("content")
    if isinstance(value, list):
        return "\n".join(p["text"] for p in value if text_part(p))
    return value if isinstance(value, str) else ""


def helper_answer(cfg, request, systems, users):
    fmt = request.get("response_format")
    title = False
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        schema = fmt.get("json_schema", fmt)
        if isinstance(schema, dict):
            body = schema.get("schema")
            properties = body.get("properties") if isinstance(body, dict) else None
            title = (
                schema.get("name") == "title"
                or (isinstance(properties, dict) and set(properties) == {"title"})
                or (isinstance(body, dict) and body.get("required") == ["title"])
            )
    if title:
        source = next((u for u in users if u.strip()), "")
        source = re.sub(
            r"^.*?\btitle\b[^:\n]*[:\n]\s*", "", source, count=1, flags=re.IGNORECASE
        )
        return json.dumps(
            {"title": " ".join(source.split()[:6])[:100] or "New conversation"}
        )
    if any(re.search(r"\bConduit\b", prompt, re.IGNORECASE) for prompt in systems):
        return None
    for prompt in [*systems, *users[-1:]]:
        if HEADER.search(preamble(prompt)) or any(
            m in prompt.lower() for m in DISCUSSION_MARKERS
        ):
            return None
    for prompt in systems:
        for pattern in cfg["helpers"]:
            match = pattern.search(prompt)
            if match:
                if re.search(r"summar|compact|compress", match[0], re.IGNORECASE):
                    source = next((u for u in users if u.strip()), "")
                    return " ".join(source.split()[:60])[:450] or "OK"
                return "(pass)"
    return None


def preamble(prompt):
    # Bound metadata even if a truncated block has no closing rules section.
    return re.split(NEW_MESSAGES, prompt[:16384], maxsplit=1, flags=re.IGNORECASE)[0]


# Hermes appends these sections as a single suffix. Match the first heading
# only at a paragraph boundary, preserving the user's spacing verbatim.
CONDUIT_CONTEXT = re.compile(
    r"\n\n(?:Bot workstreams\.|Direction order:|Conduit notifications:)(?=\s|$)"
)
MARKER = re.compile(r"\[conduit-bridge-delivery (m_[A-Za-z0-9_-]+)\]")


def inbox_text(text):
    heading = CONDUIT_CONTEXT.search(text)
    if not heading:
        return text
    body = text[: heading.start()]
    # Only expose a bare delivery marker if the suffix follows it immediately
    # and fits within 16 Ki characters (including the blank line).
    if MARKER.search(text) and (
        not MARKER.fullmatch(body.lstrip())
        or len(text) - len(body) > 16 * 1024
        or MARKER.search(text, heading.start())
    ):
        return text
    return body


def classify(cfg, bot, request):
    messages = request["messages"]
    users = [content(m) for m in messages if m["role"] == "user"]
    if bot.get("delivery") == "inbox":
        users = [inbox_text(user) for user in users]
    latest = users[-1] if users else ""
    systems = [content(m) for m in messages if m["role"] == "system"]
    answer = helper_answer(cfg, request, systems, users)
    if answer is not None:
        return latest, None, answer

    parts = next(
        (m.get("content") for m in reversed(messages) if m["role"] == "user"), None
    )
    prefix = preamble(latest)
    header = HEADER.search(prefix)
    lower = latest.lower()
    loose = sum(marker in lower for marker in DISCUSSION_MARKERS) >= 2
    block = BLOCK.search(latest)
    current = True
    # A malformed current header must not inherit another room's identity.
    if not header and not (loose and "[discussion:" in lower):
        for system in reversed(systems):
            header = HEADER.search(preamble(system))
            if header:
                if not loose:
                    block = BLOCK.search(system)
                break
        if not header:
            current = False
            header = next(
                (
                    h
                    for old in reversed(users[:-1])
                    if (h := HEADER.match(preamble(old)))
                ),
                None,
            )

    if header or loose:
        identity = IDENTITY.search(prefix)
        handle = header[2] if header else identity[1] if identity else None
        required = REQUIRED.search(block[2]) if header and block else None
        handles = [*bot["handles"], "all", "everyone"]
        if header:
            handles.append(header[2])
        aliases = "|".join(re.escape(h.lstrip("@")) for h in handles)
        mentions = re.compile(r"(?<!\w)@(?:" + aliases + r")(?![\w-])", re.IGNORECASE)
        # Exclude the bot's own introduction even when the room header is malformed.
        if block:
            target = block[1]
        else:
            target = IDENTITY.sub("", HEADER.sub("", prefix)) + latest[len(prefix) :]
        reason = (
            required[1] if required else "mention" if mentions.search(target) else None
        )
        if header and current and LEAD.match(header.string, header.end()):
            if ROUTING_MESSAGE.search(header.string, header.end()):
                reason = "lead routing"
        if reason == "mention" and not bot["wake_on_bot_mentions"]:
            speakers = {
                h.lstrip("@").casefold()
                for item in cfg["bots"].values()
                for h in item["handles"]
            }
            if header:
                participants = header.string[header.end() :].split("\n", 1)[0]
                speakers.update(
                    h.casefold()
                    for h in re.findall(r"@([\w-]+(?:\.[\w-]+)*)", participants)
                )

            bot_speaking = False
            for line in target.splitlines():
                prefix_match = re.match(
                    r"^(?:- +)?(?:\[[^\]]+\] +)?(?:- +)?(?:\*\*)?@?"
                    r"([\w.'’-]+(?:[ \t]+[\w.'’-]+)*)(?:\*\*)?(?: \([^()]*\))?(?:\*\*)?:(?:\*\*)?(?:\s|$)",
                    line,
                    re.IGNORECASE,
                )
                if prefix_match:
                    name = prefix_match[1].casefold()
                    bot_speaking = name in speakers and name not in ("user", "the user")
                if mentions.search(line) and not bot_speaking:
                    break
            else:
                reason = None
        group = {
            "room": header[1] if header else None,
            "handle": handle,
            "addressed_reason": reason,
        }
        if not reason:
            return latest, group, "(pass)"
    else:
        group = None

    if isinstance(parts, list):
        omitted = sum(not text_part(part) for part in parts)
        if omitted:
            if not latest.strip():
                return (
                    latest,
                    group,
                    "Attachments aren't supported yet. Please send your message as text.",
                )
            latest += f"\n[{omitted} attachment(s) omitted]"
    return latest, group, None if group or latest.strip() else "How can I help?"
