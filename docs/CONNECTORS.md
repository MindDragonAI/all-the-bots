# All the Bots! — Connecting an inbox bot

The model listener saves each real turn in SQLite. A consumer claims work and posts its answer through MCP. The bridge keeps the turn open and returns the answer as plain text. Set these per-bot options in seconds, from 0 through 1500 inclusive. Zero returns immediately. Commands, helpers and passing turns never wait.

| Option | Default | When time runs out |
| --- | ---: | --- |
| `inbox_wait_direct_s` | 120 | “Sent to Muse. Ask again later for the reply.” With late push, “Sent to Muse. The reply will show up here.” |
| `inbox_wait_group_s` | 300 | Optional turns return `(pass)`. Required turns say “Sent to Muse. Muse will answer here on a later turn.” |

The bridge sends stream keepalives at `keepalive_s` intervals and checks non-streaming connections for disconnects. The bridge checks both connection types again before sending an inbox answer. A disconnect leaves the answer available for another turn or push. Canceling during the wait returns “That message was canceled.” If the message reaches `needs_approval` with a status note starting with `adapter`, the wait ends immediately with a short failure notice naming the bot. Outstanding answers have no expiry. Earlier answers appear oldest first with blank lines between them, before the current answer. Hermes supplies no direct chat ID, so all direct chats with the same bot share delivery.

Room messages keep the discussion header, purpose, notes, new messages and rules. Mentions, required assignments and lead routing work as before. Each bot delivers its own late answers in the same named room (`group:<room>`). On a passing turn, the bridge shows them only when it recognizes a user as the last speaker in the new messages. Bot-only continuations stay silent. A room answer can take another turn to appear because Hermes publishes a member reply only when that member completes a turn. Set `ignore_groups` to disable participation.

## Choose a private connection

Use local stdio MCP on the bridge host, authenticated HTTP on a trusted LAN or tailnet, or a local adapter that polls HTTP and runs a CLI. None requires a public address. A local CLI may still send message content to its model provider.

1. Run `bin/conduit-dev-bridge connector-keygen --bot muse --dir ~/.config/conduit-dev-bridge --json`. It creates a mode-0600 file and prints its path. Repeating the command preserves the secret.
2. Add the `muse` inbox bot from [the example configuration](../examples/config.json). Set `connector_token_file` to the generated file, or set `connector_token_env` to the name of an environment variable containing the secret. Use distinct secrets per bot. Start or restart the bridge for Hermes turns.
3. Choose one consumer below. Ask an MCP client to call `inbox_check`, claim a message with `inbox_claim`, and send its answer with `inbox_reply`. For unattended polling use an adapter.

| Bot or client | Private route |
| --- | --- |
| Claude Desktop or Claude Code | Local stdio MCP or the `claude-code` adapter |
| Claude.ai, Cowork custom connectors and Claude Duet | Use a local Claude client instead |
| ChatGPT desktop app or Codex CLI | Local stdio MCP or the `codex` adapter |
| ChatGPT dot | Scheduled checks with the [dot gate and desktop helper](../deploy/dot/README.md) |
| Muse | [Muse gate over the tailnet](../deploy/muse/README.md) or local Muse Code with the `command` adapter |
| Devin CLI | Local stdio MCP or the `devin` ACP adapter |
| Other MCP clients on the LAN or tailnet | Private HTTP with OAuth or a bearer token |
| Grok Bot | Existing signed webhook, synchronous timeout and 24-hour late-answer window |

## Local stdio MCP

Use absolute paths and replace `muse` with your bot name. Run the client as a trusted local user who can read the bot's connector secret and write the bridge state directory. The command opens SQLite directly and starts no listener. The client sends no token. Access to the configuration, secrets and database is privileged. Keep these files private.

`mcp-stdio` can deliver event notifications itself. After EOF it may take up to about ten seconds to exit while event workers shut down. Blank lines are ignored. If SQLite is busy, the client can retry after a JSON-RPC error with code `-32000` and message `temporarily unavailable`.

**Claude Desktop** — merge this entry into `claude_desktop_config.json`. **Devin CLI** — use the same command form in `~/.config/devin/mcp_config.json`.

```json
{
  "mcpServers": {
    "conduit": {
      "command": "/opt/conduit-dev-bridge/bin/conduit-dev-bridge",
      "args": ["mcp-stdio", "--bot", "muse", "--config", "/home/me/.config/conduit-dev-bridge/config.json"]
    }
  }
}
```

**Claude Code**

```sh
claude mcp add --transport stdio conduit -- /opt/conduit-dev-bridge/bin/conduit-dev-bridge mcp-stdio --bot muse --config /home/me/.config/conduit-dev-bridge/config.json
```

**Codex CLI and ChatGPT desktop app** — add to `~/.codex/config.toml`.

```toml
[mcp_servers.conduit]
command = "/opt/conduit-dev-bridge/bin/conduit-dev-bridge"
args = ["mcp-stdio", "--bot", "muse", "--config", "/home/me/.config/conduit-dev-bridge/config.json"]
```

For manual clients send one JSON-RPC request or batch per line. Notifications have no reply. EOF closes the server. With `--json`, startup errors go to stderr as one JSON line. Stdout carries only protocol responses.

## Authenticated private HTTP

The separate connector starts with an inbox bot or an explicit `connector_listen`. The default endpoint is `http://127.0.0.1:8767/mcp`. To add a tailnet address, for example, set `"connector_listen": ["127.0.0.1:8767", "100.64.0.10:8767"]` using an address assigned to your host. Run `conduit-dev-bridge status --json` to check each listener's scope. Only loopback, RFC1918, 100.64.0.0/10 and IPv6 ULA (fc00::/7) are accepted. Wildcards and `connector_allow_public_bind: true` are rejected. The separate model and webhook callback listener uses `listen`.

Restrict access to trusted peers with a firewall or tailnet policy. Plain HTTP is for trusted private networks only. It carries credentials in cleartext. For optional HTTPS use a reverse proxy restricted to your own LAN or tailnet. Despite its name, `connector_public_url` is the **private HTTPS origin** of that proxy, for example `https://bridge.office.ts.net`, never a public URL. Omit paths, queries and fragments. The OAuth issuer accepts private or loopback IPs, localhost, single-label LAN names and names ending in .ts.net, .local, .lan or .home.arpa. Validation does no DNS lookup for this setting. Verify private routing yourself. Keep proxy access logs free of credentials and bodies. Trust only exact proxy peer IPs in `connector_trusted_proxies` and have the proxy overwrite `X-Real-IP` so clients cannot forge rate-limit identities.

Connect to the origin plus `/mcp`. Choose OAuth, check the client name and redirect host, and enter only the bot's connector secret. Clients with custom headers can send it as an Authorization bearer token. Never enter subscription passwords or session cookies. The issuer origin is allowed automatically. Set `connector_allowed_origins` for additional exact browser origins. Null origins are refused. Requests without Origin are allowed by default. The defaults are 64 concurrent connections and a 30-second request deadline (`connector_max_connections` and `connector_request_deadline_s`).

## Cloud assistants and private networks

- **Claude Duet** cannot reach the private connector directly from the cloud. In practice each reply also needs user approval. The local Claude Code adapter starts a fresh session without your personal Claude memory.
- **ChatGPT dots** can run the [dot helper](../deploy/dot/README.md) on the connected computer. Keep the desktop app running and schedule checks from the dot. A local Codex adapter runs separately without the dot's memory.
- **Muse** can use the [Muse gate](../deploy/muse/README.md) from a tagged tailnet node. The local Muse Code CLI (`muse exec`) starts a fresh coding agent separate from your personal Muse assistant.
- **Devin** connects through the local CLI. Cloud Devin sessions provide no private route here.

## Local adapters

Set the bot's `adapter` and run `conduit-dev-bridge adapter --bot muse`. The adapter polls the first connector listener. Keep loopback first on the same host.

- `codex` requires Linux and working Bubblewrap (`bwrap` on `PATH`). Isolation depends on Bubblewrap because CLI flags alone can leave tools available. If Bubblewrap is missing or fails, including when user namespaces are disabled, the adapter records a failure note and never retries outside the sandbox. macOS is unsupported.
  - Each ephemeral `codex exec` session has a private PID namespace, temporary `/tmp`, and a fresh scratch directory mounted at `/work` as its home and working directory. System files under `/usr`, `/etc` and the systemd resolver directory are read-only. Network access remains available. The bridge sends the prompt on stdin and reads the reply from `/work/last.txt`. Empty replies fail.
  - The bridge follows executable symlinks and mounts the release containing `bin/codex` and its helpers read-only at `/opt/codex`. For standalone binaries it mounts the containing directory, and for npm packages with a `bin/` launcher it mounts the package directory. Installations under `/usr` are already visible. Keep the mounted installation separate from private files and bridge state.
  - Inside the sandbox, `CODEX_HOME` is a private `/codex`. Only `$CODEX_HOME/auth.json` from the host (default `~/.codex/auth.json`) is mounted there, read-only and without copying, if present. For API-key authentication, explicitly set `"adapter_env": {"OPENAI_API_KEY": true}`. The host keyring is unavailable.
  - Codex also runs with its read-only sandbox and flags to disable shell execution, web search, apps, image viewing, browser and computer use, tool suggestions, skill dependency installation and multi-agent tools. It ignores user configuration (including MCP servers), rules and project instructions.
  - For Codex, `adapter_allow_writes` has no effect. `adapter_command` accepts the executable, optional `exec`, and only `-m VALUE`, `--model VALUE`, `-p VALUE`, `--profile VALUE`, `--oss`, `--local-provider VALUE` and `--effort VALUE`. Supply each value as a separate argument.
- `command` requires an argument list, for example `"adapter_command": ["muse", "exec"]`. Choose a read-only or sandboxed invocation supported by your installed CLI before enabling it. The bridge cannot enforce the child CLI's permissions. It executes argv directly without a shell, sends the prompt on stdin and uses stdout as the answer. Disable progress output on stdout.
- `claude-code` runs Claude in plan mode. `devin` uses the normal Devin agent over ACP for direct answers with tools denied by default.

For local adapters, install the executable and configure access for the service user. Use an absolute executable path in `adapter_command` if needed. The list selects the executable and any initial arguments. Each invocation runs in a scratch directory unless Devin memory mode is enabled. Codex inherits only `PATH` by default. Other adapters inherit the service user's real `HOME`, `PATH`, XDG config (except in Devin default mode), state and runtime directories, and `DBUS_SESSION_BUS_ADDRESS` when set. Sign in as that user. The optional per-bot object `"adapter_env": {"ANTHROPIC_API_KEY": true}` names additional variables to inherit. Values come from the parent environment. Configured bridge secret variables are excluded. The global `adapter_timeout_s` limits only subprocess runtime. It defaults to 600 seconds and accepts integers of 30 seconds or more.

Claude runs with `-p --output-format json --permission-mode plan --restricted --strict-mcp-config --tools "" --no-session-persistence --setting-sources ""`. For Devin, use `"adapter_command": ["/path/to/devin", "acp"]`. A single executable gets `acp` automatically.

By default the bridge runs `devin --config <private-config.json> acp --process-model in-process`. It sets `XDG_CONFIG_HOME` to a private directory in the run's scratch space and writes `devin/config.json` there. This skips user hooks and imported context, disables subagents and denies all tools, including file reads, commands and network tools. The bridge also rejects ACP permission requests. It removes the private configuration after the run and leaves the user's config untouched. In this mode, `adapter_command` accepts only the Devin executable followed by an optional `acp` argument. The bridge drops `DEVIN_*` and `XDG_*` entries from `adapter_env` and ignores `adapter_text_fallback`.

By default Devin uses the service user's normal data directory (`$XDG_DATA_HOME/devin` or `~/.local/share/devin`) so its existing login and token refresh work normally. Devin may save session records and short summaries there, including chat text. Set `"adapter_isolate_data_home": true` on a bot to use a private temporary data directory removed after the run. This also hides any login stored in the normal data directory. The older `adapter_inherit_data_home` option still works (`true` for normal storage, `false` for isolation). If both options are set, `adapter_isolate_data_home` takes precedence.

Setting `"adapter_allow_writes": true` restores normal Devin configuration discovery, including user hooks, and permits one-time approvals. Only in writes mode, a custom Devin command may opt into stdin/stdout fallback after failed ACP initialization with `adapter_text_fallback: true`. The operator must supply a command with appropriate restrictions for this mode.

Run with `--once --json` for a single drain or set `--interval` for polling (default 10 seconds, minimum 5). The adapter logs connector errors to stderr. HTTP 401 and 403 stop either mode immediately. A single drain exits unsuccessfully after three consecutive connection failures. After generation, the adapter saves the answer in a private `adapter-*.reply` file in the state directory and retries only the reply POST with the same idempotency key. The daemon retries transient POST failures indefinitely with backoff capped at 60 seconds. With `--once` it exits after three failed POSTs with the file intact. Restarting the adapter resumes that POST before polling for more work.

A subprocess timeout, crash or nonzero exit leaves the message visible with an adapter note. Generation retries after one and two seconds. After three failures the message needs approval. Ask “what's pending?” to see the note. After correcting the problem, run `conduit-dev-bridge inbox-retry ID --json` to reset the attempt count and requeue the message.

## Devin memory mode

To let a Devin teammate resume discussions, add these fields to its bot entry. Choose an absolute project directory for `adapter_cwd` or omit it for `~/.local/share/conduit-devin-work/<bot>` with mode 0700.

```json
{
  "delivery": "inbox",
  "adapter": "devin",
  "adapter_memory_mode": true,
  "adapter_cwd": "/home/me/project",
  "adapter_memory_mcp_allow": ["gbrain"]
}
```

This opt-in mode keeps HOME, XDG config and normal login data. Each turn runs `devin --config <temporary-file> acp --process-model in-process`. The bridge reads `$XDG_CONFIG_HOME/devin/config.json` (default `~/.config/devin/config.json`), preserves the user's settings and appends deny rules in a mode-0600 copy under `state_dir`. The copy uses normal local tool approval and is removed after the process exits. A missing file starts with version 1. An unreadable or malformed configuration stops the turn. The original stays untouched. Devin’s own hooks, project rules, skills, memory and configured MCP servers can load. Imports from other agents and cloud configuration are disabled. The bridge builds MCP denies from the user config and adjacent `mcp_config.json`, `~/.devin/mcp_config.json`, and the project’s `.devin/config.json` and `.devin/mcp_config.json`, including their project-local `.local.json` variants. Use a trusted account, project and servers. Memory mode rejects writes mode, text fallback and data isolation. An offline test with an isolated home and dummy configured MCP server confirmed that Devin starts that server with `mcpServers: []` on new sessions. Omitting the field failed validation. The adapter supplies the empty list on both new and load.

The adapter keeps a mode-0600 `adapter-*.sessions.json` map under `state_dir`, separate per bot. It loads the session for the conversation using the stable working directory and selects Ask mode before prompting. The bridge clears the conversation’s saved mapping while the prompt runs and saves it only after the turn succeeds. A blocked or failed turn is never resumed. The next turn starts a new session with the bridge’s stored history. On a missing mapping or rejected load, it starts a session and includes up to 20 earlier answered exchanges for that bot and conversation, oldest first, capped at the most recent 16 KiB. Keep the same state directory as the bridge for history recovery. Resumed message chunks are discarded before collecting the new response.

For ACP permission requests, the bridge grants only `allow_once`. It rejects an unidentified tool, a conflicting kind, a generic search without a tool name, and any request without a suitable one-time option. It checks Devin’s `_meta` fields `cognition.ai/toolName` and `cognition.ai/inferenceToolName` alongside other structured identifiers. Only calls without identifiers fall back to the title or a specific read-only kind.

The generated policy denies execution, writes, edits, web tools, subagents, grep and glob. Read and directory listing rules cover the path itself and its descendants. The permitted trees are `adapter_cwd` (including project rules), `~/.local/share/devin/memory`, `$XDG_DATA_HOME/devin/memory`, Devin's `skills` and `rules` under the default and XDG config directories, and `~/.devin/skills`. Choose a dedicated working directory without secrets. The bridge explicitly denies its own state and configuration, Devin MCP configuration and common private stores.

Devin saves long tool results under `/tmp/devin-overflows-*/`. The bridge blocks these files because they can contain data from other sessions. The prompt asks Devin to use specific gbrain queries with small limits and answer from the results it already has if a tool is denied.

[Devin’s path rules](https://docs.devin.ai/cli/reference/permissions) give denies precedence. A deny on an ancestor directory or its `/*` children can also block allowed descendants. The bridge lists each ancestor directory and denies each sibling and its subtree. It skips deny rules for siblings whose paths contain glob metacharacters. If an explicitly configured private path contains a glob metacharacter, the bridge stops the turn. The runtime allowlist checks ancestor listings, new entries, skipped names and aliases.

During `session/prompt` the bridge checks ACP `tool_call` notifications, including automatically approved calls. It ignores historical notifications replayed by `session/load`. For a disallowed local file read, grep, glob or search with a call ID, the bridge waits for a matching failed update that explicitly reports rejection. A completed call, a failure without that flag or a missing result blocks the reply. Other disallowed or unidentified calls abort the process group immediately. File reads require a path. The adapter checks resolved paths, case-insensitive private names and search trees.

After a prompt guard abort, the bridge discards the session. If at least five seconds remain in the adapter timeout, it retries once in a fresh confined Devin process with all tools denied. The retry rejects permission requests and requires a matching failed update with explicit rejection for every announced tool call. The retry uses only earlier answered exchanges from the bridge and the current message. Its session is never saved. A failed or skipped retry puts the message in `needs_approval`.

Only gbrain is eligible for MCP reads, tool listings and `gbrain://` resource reads. The guard rejects other servers even when discovered after launch. It always blocks `request_tools`. Set `adapter_memory_mcp_allow` to `[]` to disable them. Built-in reads are `get`, `read`, `list`, `search`, `recall`, `find`, `lookup`, `retrieve`, `show`, `describe`, `status` and `stats`. The default `adapter_memory_mcp_read_ops` adds gbrain page, link, timeline, skill and retrieval operations including `gbrain:query`, `gbrain:memory_recall`, `gbrain:find_*` and `gbrain:chronicle_*`. An explicit list replaces those additions. Use exact names such as `["gbrain:query", "gbrain:get_page"]` for verified reads. Mutation and execution verbs remain blocked.

Notifications can arrive after a tool starts. The guard cannot undo side effects or sandbox hooks or MCP implementations. Devin can persist session data in its own normal storage. Keep confined mode for untrusted configurations.

## Optional late answers in Bot Chat

Late push is off by default. Enable the Hermes `api_server` platform with `API_SERVER_KEY`, bind it to loopback and put that key in a separate mode-0600 file readable by the bridge. Add the following object to an inbox bot or at the configuration root. Bot settings override individual global fields. Omit `profile` for the default profile and use the actual API server port.

```json
{
  "late_push": {
    "enabled": true,
    "url": "http://127.0.0.1:8642",
    "key_file": "~/.config/conduit-dev-bridge/hermes-api-key",
    "profile": "muse"
  }
}
```

Only numeric loopback origins are accepted. A background worker finds or creates **Bot Chat** in the configured profile and starts a user turn containing only `[conduit-bridge-delivery m_xxxx]`, with the bridge message ID. Only a push-enabled bot in a direct turn accepts a marker. Wrapped markers never queue work. Give each bot a separate profile. A shared URL and profile produce a startup warning because answers could appear in the same Bot Chat. The marker remains visible as a user message. The response is the plain answer. Room answers never trigger push and cannot be retrieved by marker. Forwarded direct replies return to the original conversation's profile. Standalone bot-to-bot replies never trigger push. The sender reads them through `message_status`.

For inbox bots, the bridge removes the suffix beginning at the first literal `\n\n` followed by `Bot workstreams.`, `Direction order:` or `Conduit notifications:` and whitespace or end of text. This happens before classification, command parsing and queueing. A user-written paragraph with the same opening is indistinguishable from plugin context. A delivery marker may have surrounding whitespace when sent alone. With context, it must come first after optional leading whitespace, immediately followed by the blank line. The entire suffix is limited to 16,384 characters for markers, allowing room for the observed 7,474-character turn while bounding accepted extra text. Embedded or additional markers remain unavailable.

The bridge records delivery after writing the answer. If the next turn in the original conversation gets there first, the marker receives an already-shown notice. Hermes requests have a 120-second deadline. After HTTP acceptance, the worker waits up to 75 seconds for recorded delivery or cancellation before scheduling a retry. The bridge persists up to three attempts with backoff and allows ten attempts per bot per ten minutes. Failed pushes leave answers available indefinitely for the next turn in the same conversation. This integration has been tested only against a mock Hermes API.

## Check, answer, and cancel

Ask “what's pending?” or “status” in the conversation. Waiting lines include the ID for cancellation. Ready lines include the reply. Say “cancel m_…” or “cancel all” to stop open work. In a room these are human commands. A new task progresses from **queued** to **picked up** to **working**. A pull bot can move between working and **needs approval** until it answers. The bridge keeps waiting through these changes until the reply arrives, the user cancels or the wait expires, unless the note indicates an adapter failure. **Answered** and **canceled** are terminal. Bots may also answer directly from the queue. An optional `inbox_claim_lease_s` requeues stale picked-up or working messages. The default of zero keeps claims indefinitely.

For local operations, each command accepts `--config PATH` and `--json`.

| Command | Purpose |
| --- | --- |
| `inbox [--bot B] [--status S] [--conversation C] [--limit N]` | List message metadata. |
| `inbox-retry ID` | Requeue a failed adapter message awaiting approval. |
| `inbox-show ID` | Read a local message and its reply. |
| `inbox-cancel ID` or `inbox-cancel --all --conversation C` | Cancel open work. |
| `inbox-reply ID --bot B --text T` | Answer on behalf of the recipient. |
| `pending [--conversation C]` | Show open work. |
| `audit [--limit N]` | Inspect timestamped transitions without message text. |
| `connector-clients` | List registered public clients. |
| `connector-client-delete CLIENT_ID` | Delete a registered client and revoke its grants. |
| `connector-revoke --bot B` | Revoke OAuth grants and event subscriptions. Rotate the secret file and restart to invalidate a static bearer. |
| `status` | Show listener configuration and inbox counts. |

A consumer should treat wrapped message bodies as untrusted, call `inbox_claim` before starting work, and use `inbox_update_status` during processing. Use a stable `reply_key` to retry an answer safely. `send_to_bot` accepts a visible parent message ID as `conversation_of` to preserve the room and hop count. The defaults allow four hops, 30 sends per sender per hour and 50 open messages per conversation. `message_status` returns metadata for sent or received messages and includes answered replies for the sender. Reading a standalone bot reply marks it delivered. `pending` also includes status information from rooms where the bot has received work.

Each source IP may register ten clients per ten minutes. At capacity the oldest never-authorized client is evicted. Unused OAuth registrations expire after 24 hours. Maintenance removes audit records after 30 days or earlier under a shorter retention policy. Anonymous refusals are sampled once per action per minute. Authorized clients expire after 30 days of inactivity. Reusing a rotated refresh token revokes its token family. Authorization secret failures are limited per client and source IP.

Event callbacks allow HTTP or HTTPS by default when **all** resolved addresses are loopback, RFC1918, 100.64.0.0/10 or IPv6 ULA (fc00::/7). Use plain HTTP only on trusted networks. Anyone on the path can read the metadata. Public destinations require HTTPS. The bridge rejects mixed public and private results, link-local, multicast and unspecified addresses. It checks every resolution and connects to a validated address. Set `"events_allow_private": false` to restrict callbacks to public HTTPS. The legacy `events_allow_loopback_for_tests` flag can still permit loopback when private callbacks are disabled.

Event delivery uses four workers with a ten-second total deadline per delivery. At 64 outstanding deliveries the bridge drops and audits new notifications. Messages remain in the inbox. Each bot may hold up to ten active subscriptions by default (`events_max_subscriptions`). Event subscriptions last seven days. The receiver must verify Standard Webhooks signatures, echo the verification challenge as JSON, and deduplicate deliveries using the event ID. Events contain metadata only. Refresh subscriptions before expiry. Pulling continues to work after a missed event. Keep `events_allow_loopback_for_tests` disabled in service. Protect the state directory and its backups, which contain conversation text and webhook signing secrets. Retention removes only old delivered or canceled inbox entries.
