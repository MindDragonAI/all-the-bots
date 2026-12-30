import argparse
import errno
import json
import os
import re
import secrets
import signal
import sqlite3
import stat
import sys
import threading
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from . import __version__
from .core import (
    UsageError,
    connector_scope,
    credential,
    env_name,
    load,
    read_secret,
    url_for,
    validate_url,
)
from .onboarding import TOKEN_NAME, callback_warnings, example, setup_prompt
from .server import Bridge, encode, http
from .store import Store
from .inbox import Inbox, OPEN, META, rows


def permissions(paths):
    modes = {
        str(path): format(stat.S_IMODE(path.stat().st_mode), "04o")
        for path in paths
        if path.exists()
    }
    warnings = [
        f"check permissions on {path} ({mode})"
        for path, mode in modes.items()
        if mode != ("0700" if Path(path).is_dir() else "0600")
    ]
    return {"permissions": modes, "warnings": warnings}


def keygen(directory, bot=None, connector=False):
    root = Path(directory).expanduser()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    created = []
    if bot is not None and not re.fullmatch("[a-z0-9_-]+", bot):
        raise UsageError("invalid bot ID")
    names = (
        [bot + (".connector_token" if connector else ".reply_token")]
        if bot
        else ["api_key", "reply_token"]
    )
    for name in names:
        try:
            fd = os.open(root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as file:
            file.write(secrets.token_urlsafe(36) + "\n")
        created.append(name)
    return {
        "ok": True,
        "created": created,
        **permissions([root, *(root / n for n in names)]),
    }


def initialize(args):
    root = Path(args.dir).expanduser().absolute()
    cfg = example(args.bot, args.display_name, args.callback_url, root)
    if root != Path("~/.config/conduit-dev-bridge").expanduser():
        cfg["state_dir"] = str(root / "state")
    created = [str(root / name) for name in keygen(root)["created"]]
    path = root / "config.json"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as file:
            json.dump(cfg, file, indent=2)
            file.write("\n")
        created.append(str(path))
    return {
        "ok": True,
        "created": created,
        **permissions([root, path, root / "api_key", root / "reply_token"]),
    }


# Shared by argparse and the SDK. Hermes does not start the service.
COMMANDS = {
    "status": (),
    "inbox": ("--bot", "--status", "--conversation", "--limit"),
    "inbox-retry": ("id",),
    "inbox-show": ("id",),
    "inbox-cancel": ("id", "--all", "--conversation"),
    "inbox-reply": ("id", "--text", "--bot"),
    "pending": ("--conversation",),
    "connector-keygen": ("--dir", "--bot"),
    "connector-clients": (),
    "connector-client-delete": ("client_id",),
    "connector-revoke": ("--bot",),
    "audit": ("--limit",),
    "adapter": ("--bot", "--once", "--interval"),
    "health": (),
    "turns": ("--limit", "--bot", "--status"),
    "turn": ("turn_id",),
    "reply": ("turn_id", "--text", "--pass", "--url", "--reply-token-env", "--bot"),
    "keygen": ("--dir", "--bot"),
    "purge": ("--older-than", "--dry-run"),
    "selftest": (),
    "init": ("--dir", "--bot", "--display-name", "--callback-url"),
    "setup-prompt": (
        "--bot",
        "--display-name",
        "--callback-url",
        "--reply-token-env",
        "--signature-header",
        "--template",
        "--handles",
    ),
}


def arguments(command):
    for name in ("--json", "--config", *COMMANDS.get(command, ())):
        opts = {}
        if name in ("--json", "--pass", "--dry-run", "--all", "--once"):
            opts = {"flag": True}
        elif name == "--older-than":
            opts = {"kind": int}
        elif name == "--limit":
            opts = {"kind": int, "default": 20}
        elif name == "--bot" and command == "init":
            opts = {"default": "dev"}
        elif name == "--signature-header":
            opts = {"default": "X-CDB-Signature", "choices": ("X-CDB-Signature",)}
        elif name == "--template":
            opts = {"default": "standard", "choices": ("standard", "sensitive")}
        yield name, opts


class Parser(argparse.ArgumentParser):
    def error(self, message):
        if sys.argv[1:2] == ["mcp-stdio"] and "--json" in sys.argv:
            self.exit(
                2,
                json.dumps(
                    {
                        "ok": False,
                        "error": "invalid mcp-stdio arguments; --bot NAME is required",
                    }
                )
                + "\n",
            )
        super().error(message)


def parse():
    parser = Parser(prog="conduit-dev-bridge")
    parser.add_argument("--version", action="version", version=__version__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    stdio = subs.add_parser("mcp-stdio")
    stdio.add_argument("--bot", required=True)
    stdio.add_argument("--config")
    stdio.add_argument("--json", action="store_true")
    for command in ("serve", *COMMANDS):
        sub = subs.add_parser(command)
        if command == "reply":
            group = sub.add_mutually_exclusive_group(required=True)
        for name, opts in arguments(command):
            if opts.pop("flag", False):
                opts["action"] = "store_true"
            if "kind" in opts:
                opts["type"] = opts.pop("kind")
            if name in ("--dir", "--older-than") or (
                name == "--bot" and command == "setup-prompt"
            ):
                opts["required"] = True
            if command == "inbox-cancel" and name == "id":
                opts["nargs"] = "?"
            if command in (
                "connector-keygen",
                "connector-revoke",
                "adapter",
                "inbox-reply",
            ) and name in ("--bot", "--text"):
                opts["required"] = True
            target = (
                group if command == "reply" and name in ("--text", "--pass") else sub
            )
            target.add_argument(name, **opts)
    return parser.parse_args()


def run(args, services=None):
    config = getattr(args, "config", None)
    if args.cmd in ("init", "keygen"):
        if config:
            raise UsageError("init and keygen use --dir, not --config")
        if not args.dir:
            raise UsageError("--dir is required")
    if args.cmd == "init":
        return initialize(args)
    if args.cmd == "connector-keygen":
        if not args.bot:
            raise UsageError("missing bot")
        return keygen(args.dir, args.bot, True)
    if args.cmd == "keygen":
        return keygen(args.dir, getattr(args, "bot", None))
    if args.cmd == "selftest":
        from .selftest import selftest

        return selftest()
    selected = config or os.environ.get("CDB_CONFIG") or None
    path = Path(selected or "~/.config/conduit-dev-bridge/config.json").expanduser()
    if args.cmd == "setup-prompt":
        if not path.exists():
            if selected is not None:
                raise UsageError("config file not found, check --config or CDB_CONFIG")
            return setup_prompt(args, None)
        return setup_prompt(args, path)
    cfg = load(path)
    if args.cmd == "mcp-stdio":
        from .connector import stdio

        return stdio(cfg, args.bot)
    urls = [url_for(addr) for _, addr in cfg["addresses"]]
    if args.cmd == "serve":
        os.umask(0o077)
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        files = [path, Path(cfg["api_key_file"]), Path(cfg["reply_token_file"])]
        for bot in cfg["bots"].values():
            files.extend(
                Path(bot[k]).expanduser()
                for k in (
                    "webhook_secret_file",
                    "reply_token_file",
                    "connector_token_file",
                )
                if bot.get(k)
            )
            if bot["late_push"].get("enabled"):
                files.append(Path(bot["late_push"]["key_file"]))
            url = bot["webhook_url"]
            if url and any("Plain HTTP" in w for w in callback_warnings(url)):
                print(
                    "Warning: plain HTTP webhook host",
                    urlsplit(url).hostname,
                    file=sys.stderr,
                )
        if any(f.exists() and f.stat().st_mode & 0o044 for f in files):
            print(
                "Warning: config or secret file readable by group or others",
                file=sys.stderr,
            )
        with Bridge(cfg) as bridge:
            print(json.dumps({"ok": True, "listen": bridge.urls}), flush=True)
            stop.wait()
        return None
    if args.cmd == "health":
        checks = []
        for url in urls:
            try:
                with http.open(url + "/healthz", timeout=5) as response:
                    ok = json.load(response).get("ok") is True
            except (OSError, HTTPException, ValueError, AttributeError):
                ok = False
            checks.append({"url": url, "ok": ok})
        return {"ok": all(c["ok"] for c in checks), "checks": checks}
    if args.cmd == "reply":
        base = (args.url or urls[0]).rstrip("/")
        validate_url(base, callback=True)
        skip = getattr(args, "pass")
        if (args.text is None) != skip:
            raise UsageError("choose exactly one of --text or --pass")
        if services is None:
            source = cfg
            if getattr(args, "bot", None):
                bot = cfg["bots"].get(args.bot)
                if bot is None:
                    raise UsageError("unknown bot")
                if "reply_token_file" in bot or "reply_token_env" in bot:
                    source = bot
            token = credential(source, "reply_token", args.reply_token_env)
        else:
            # Hermes grants access only to manifest-declared secrets.
            name = (
                args.reply_token_env if args.reply_token_env is not None else TOKEN_NAME
            )
            if env_name(name) != TOKEN_NAME:
                raise UsageError("undeclared Hermes secret")
            token = (services.secrets.get(name) or "").strip().encode()
        if not token or not re.fullmatch(r"[\w-]+", args.turn_id):
            raise UsageError("invalid turn or missing token")
        req = Request(
            f"{base}/v1/turns/{args.turn_id}/reply",
            encode({"text": args.text or "", "pass": skip}),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token.decode(),
            },
        )
        with http.open(req, timeout=10) as response:
            return json.load(response)
    if args.cmd == "adapter":
        from .adapters import run_adapter

        previous = signal.getsignal(signal.SIGTERM)

        def terminate(*_):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, terminate)
        try:
            return run_adapter(cfg, args)
        finally:
            signal.signal(signal.SIGTERM, previous)
    store = Store(cfg["state_dir"])
    inbox = Inbox(store, cfg)
    if args.cmd == "inbox-reply":
        return inbox.tool(
            args.bot, "inbox_reply", dict(id=args.id, text=args.text), "operator"
        )
    with inbox.transaction() as db:
        if args.cmd == "inbox-retry":
            row = db.execute(
                "SELECT * FROM inbox_messages WHERE id=? AND status='needs_approval' AND status_note LIKE 'adapter%'",
                (args.id,),
            ).fetchone()
            if not row:
                raise UsageError("expected an adapter failure awaiting approval")
            inbox.transition(
                db,
                "operator",
                row,
                "queued",
                "retry",
                attempts=0,
                status_note="",
                claim_owner=None,
                claimed_at=None,
            )
            return {"ok": True, "id": args.id}
        if args.cmd == "inbox-show":
            row = db.execute(
                "SELECT * FROM inbox_messages WHERE id=?", (args.id,)
            ).fetchone()
            return dict(row) if row else {"ok": False, "error": "unknown message"}
        if args.cmd in ("inbox", "pending"):
            clauses = [OPEN if args.cmd == "pending" else "1"]
            values = []
            for field in ("bot", "status", "conversation"):
                if value := getattr(args, field, None):
                    clauses.append(field + "=?")
                    values.append(value)
            return rows(
                db,
                f"SELECT {META} FROM inbox_messages WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at LIMIT ?",
                (*values, getattr(args, "limit", -1)),
            )
        if args.cmd == "inbox-cancel":
            if bool(args.id) == bool(args.all) or args.all and not args.conversation:
                raise UsageError("specify id or --all --conversation")
            matches = rows(
                db,
                f"SELECT * FROM inbox_messages WHERE {OPEN} AND (? IS NULL OR id=?) AND (? IS NULL OR conversation=?)",
                (args.id, args.id, args.conversation, args.conversation),
            )
            for r in matches:
                inbox.transition(
                    db, "operator", r, "canceled", "cancel", canceled_at=time.time()
                )
            return {"ok": bool(matches) or args.all, "count": len(matches)}
        if args.cmd == "audit":
            return rows(
                db, "SELECT * FROM audit ORDER BY rowid DESC LIMIT ?", (args.limit,)
            )
        if args.cmd == "connector-client-delete":
            db.execute("DELETE FROM grants WHERE client=?", (args.client_id,))
            return {
                "ok": bool(
                    db.execute(
                        "DELETE FROM clients WHERE id=?", (args.client_id,)
                    ).rowcount
                )
            }
        if args.cmd == "connector-clients":
            from .store import expire_clients

            expire_clients(db)
            return [
                dict(
                    client_id=r["id"],
                    client_name=r["name"],
                    redirect_uris=json.loads(r["redirects"]),
                )
                for r in db.execute("SELECT * FROM clients")
            ]
        if args.cmd == "connector-revoke":
            if args.bot not in cfg["bots"]:
                raise UsageError("unknown bot")
            db.execute("DELETE FROM grants WHERE bot=?", (args.bot,))
            db.execute("DELETE FROM subscriptions WHERE bot=?", (args.bot,))
            return {"ok": True}
        inbox_counts = dict(
            db.execute("SELECT status,count(*) FROM inbox_messages GROUP BY status")
        )

    if args.cmd == "purge":
        if args.older_than is None or args.older_than < 0:
            raise UsageError("--older-than requires a nonnegative number of days")
        return {
            "ok": True,
            "dry_run": args.dry_run,
            "count": store.purge(args.older_than, args.dry_run),
        }
    if args.cmd == "turn":
        return store.get(args.turn_id) or {"ok": False, "error": "unknown turn"}
    if args.cmd == "turns":
        return store.recent(max(0, args.limit), args.bot, args.status)
    bots = {
        name: {
            "display_name": bot["display_name"],
            "webhook_configured": bool(bot["webhook_url"]),
            "secret_present": secret_present(bot["webhook_secret_file"], services),
        }
        for name, bot in cfg["bots"].items()
    }
    return {
        "config": str(path),
        "listen": cfg["listen"],
        "bots": bots,
        "state_dir": cfg["state_dir"],
        "counts": store.counts(),
        "inbox_counts": inbox_counts,
        "connector_listen": cfg["connector_listen"],
        "connector_listeners": [
            {"listen": value, "scope": connector_scope(addr[0])}
            for value, (_, addr) in zip(
                cfg["connector_listen"], cfg["connector_addresses"]
            )
        ],
    }


def secret_present(path, services):
    if services is None:
        return bool(read_secret(path))
    try:
        return bool(
            path
            and os.access(Path(path).expanduser(), os.R_OK)
            and Path(path).expanduser().stat().st_size
        )
    except OSError:
        return False


def execute(args, services=None):
    try:
        result = run(args, services)
    except HTTPError as exc:
        result = {"ok": False, "status": exc.code}
        exc.close()
    except (
        ValueError,
        TypeError,
        AttributeError,
        OSError,
        HTTPException,
        sqlite3.Error,
        re.error,
        OverflowError,
    ) as exc:
        reason = "invalid configuration or operation failed"
        if isinstance(exc, UsageError):
            reason = str(exc)
        elif isinstance(exc, PermissionError):
            reason = "permission denied"
        elif isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
            reason = "listener address already in use"
        result = {"ok": False, "error": reason}
    status = int(isinstance(result, dict) and result.get("ok") is False)
    if result is None:
        return "", status
    if args.cmd == "setup-prompt" and not args.json and not status:
        return "\n\n".join(
            (
                result["routine_prompt"],
                json.dumps(result["example_config"], indent=2),
                result["hermes_profile_config"],
                "\n".join(result["steps"]),
            )
        ), status
    return json.dumps(result, indent=None if args.json else 2), status


def main():
    args = parse()
    text, status = execute(args)
    if text:
        print(text, file=sys.stderr if args.cmd == "mcp-stdio" else sys.stdout)
    return status
