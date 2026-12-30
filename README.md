# All the Bots!

<img src="docs/all-the-bots-icon.png" alt="All the Bots! icon" width="160">

Bring Grok Bot, Muse, Devin and ChatGPT dots into Hermes Conduit over a private network such as Tailscale. Send a direct message or invite multiple assistants to a Multiplayer room and mention the one you want to hear from. Answers come back as plain text.

All the Bots! is the public name of this project. The command, plugin and config directory keep the name `conduit-dev-bridge` for compatibility.

## Supported assistants

| Assistant | How it connects |
| --- | --- |
| [Grok Bot](#grok-bot) | A signed webhook triggers a routine that calls back with the answer. |
| [Muse](#muse) | Muse checks an inbox through the Muse gate over the tailnet. A local command adapter can run Muse Code instead. |
| [Devin](#devin) | A local `devin acp` adapter answers directly by default. Memory mode is optional. |
| [ChatGPT dot](#chatgpt-dot) | The dot checks its inbox through the dot gate on its own schedule. |
| [Claude](#claude) | Local Claude Code adapter only. |

Hermes treats the bridge as an OpenAI-compatible chat model. Each profile selects a bot by model ID. For inbox bots, the bridge saves messages in SQLite until the assistant or a local adapter picks them up. Inbox bots can use their own memory when their connection and permissions allow it. Ask “what's pending?” in chat to check progress.

## Limits to know before setup

- **Room replies.** The bridge waits for inbox replies inline, by default up to 300 seconds in rooms and 120 seconds in direct chats. Once a room turn ends, the bridge cannot post a late answer into the room. It appears on that bot's next eligible turn in the same room.
- **Dot schedules.** A dot that checks every 15 minutes can take that long to see a message. The computer running the ChatGPT desktop app with the dot must stay on and connected.
- **Claude Duet.** Duet is unsupported in practice. Cloud Claude apps cannot reach a private-only connector, and each Duet reply requires your approval.
- **Devin memory.** By default Devin answers directly with all tools denied, skips user hooks and does not use Devin's memory. Opting in with `adapter_memory_mode: true` permits reads from an allowlist and only approved memory MCP read operations. Commands, writes and web access are denied. Hooks and MCP servers are not sandboxed. Devin may store session data in its normal data directory in either mode. Review the [memory limits](docs/CONNECTORS.md#devin-memory-mode) before enabling it.
- **Direct chat privacy.** Late direct answers are shared across all direct chats with the same bot. If you enable [late push to Bot Chat](docs/CONNECTORS.md#optional-late-answers-in-bot-chat), a technical marker line appears above each pushed answer and cannot be hidden.

## Install

Keep a checkout at a stable path and use Python 3.11 or newer. The standalone service uses the Python standard library. From the repository root, run

```sh
mkdir -p "$HOME/.local/bin"
ln -sfn "$PWD/bin/conduit-dev-bridge" "$HOME/.local/bin/conduit-dev-bridge"
export PATH="$HOME/.local/bin:$PATH"
conduit-dev-bridge selftest --json
```

You can also run `bin/conduit-dev-bridge` or `python3 -m conduit_dev_bridge` directly from the checkout.

With the plugin SDK in Hermes **1.1.0 or later**, install the plugin from its public repository. It is not listed in the Hermes community catalog yet.

```sh
hermes plugins install https://github.com/MindDragonAI/all-the-bots
hermes plugins enable conduit-dev-bridge
hermes conduit-bridge selftest --json
```

Use the standalone launcher for `serve`. Existing systemd installations and older Hermes releases including 0.23.x can keep using the standalone bridge and custom model profile without the SDK.

## Set up an assistant

Use one Hermes profile per bot. Set the profile's model ID to the key under `bots`, point its base URL at the bridge's chat listener with `/v1` appended, and supply the bridge API key. See the [profile example](docs/SETUP.md#7-point-a-hermes-profile-at-the-bridge). The deployment examples assume separate services. If you run several on one host, give each its own ports and state directory.

### Muse

1. Follow the [Muse deployment guide](deploy/muse/README.md) to start the inbox bridge and generate the Muse connector token.
2. Install the gate on a trusted host, copy the token there and configure Tailscale Serve. Restrict access to the bridge connector to the gate host.
3. Have Muse list, claim and answer messages from a node with the required tag. Test with a direct message to the `muse` profile.

For a separate local Muse Code session, use the [command adapter](docs/CONNECTORS.md#local-adapters) with `"adapter": "command"` and `"adapter_command": ["muse", "exec"]`. Choose a read-only or sandboxed invocation for your installation.

### Devin

1. Sign in to Devin CLI as the service user. Follow [inbox setup](docs/CONNECTORS.md#choose-a-private-connection) with `devin` as the bot ID and generate its connector token.
2. Set `"delivery": "inbox"`, `"adapter": "devin"` and `connector_token_file` in the bot entry. For persistent conversations, review [Devin memory mode](docs/CONNECTORS.md#devin-memory-mode) and opt in explicitly.
3. Start or restart the bridge, then run `conduit-dev-bridge adapter --bot devin` in another terminal. Keep the [local adapter](docs/CONNECTORS.md#local-adapters) running while you chat.

### ChatGPT dot

1. Follow the [dot deployment guide](deploy/dot/README.md) to start the bridge and gate. Allow the desktop computer's tailnet IP through the gate.
2. Install `dot-inbox` and the dot connector token on that computer. Set `DOT_GATE_URL` to the trusted gate URL and run `./dot-inbox check --json`.
3. Give the dot a schedule to check, claim and reply to messages with the helper. Send a direct message to the `dot` profile to test it.

### Claude

1. Install Claude Code and sign in as the service user.
2. Create an [inbox bot and token](docs/CONNECTORS.md#choose-a-private-connection) named `claude`. Set `"adapter": "claude-code"` and restart the bridge.
3. Run `conduit-dev-bridge adapter --bot claude`. The [local adapter](docs/CONNECTORS.md#local-adapters) starts a fresh Claude Code session for each turn.

### Grok Bot

For a first installation, follow the [step-by-step Grok Bot guide](docs/SETUP.md). The following example uses `dev` for both the bot ID and the Hermes profile.

1. **Choose the callback route.** Use a private tailnet reachable by the routine, restricted by tailnet policy. For a public tunnel use the callback-only proxy in [setup](docs/SETUP.md). Set the callback base without a query, fragment or trailing /v1.
2. **Initialize the bridge.** Substitute your reachable callback base. Existing files are preserved, so edit an existing config directly if you change the tunnel.

   ```sh
   cfg="$HOME/.config/conduit-dev-bridge"
   conduit-dev-bridge init --dir "$cfg" --bot dev --display-name Dev \
     --callback-url https://bridge.example.com --json
   conduit-dev-bridge setup-prompt --bot dev --handles dev,build --json
   ```

3. **Configure Grok Bot.** Create a muted webhook routine and paste `routine_prompt`. Follow the numbered `steps`. Bots use the shared reply token by default. To isolate callbacks, generate a token with `keygen --dir DIR --bot NAME`, set that bot's `reply_token_file`, and use the receiver secret named by its generated prompt. For the shared setup, store the effective bridge reply token once in the bot's environment secret `CONDUIT_BRIDGE_REPLY_TOKEN`. Configure a distinct sender signing secret with header `X-CDB-Signature`. Save the same signing secret privately in `$cfg/dev.webhook_secret` with mode 0600. Set `bots.dev.webhook_url` in config.json to the routine's URL. Copy any desired aliases from `example_config`. The helper prints a fresh example and never edits the running config. Use `--template sensitive` for read-only lookups. Require actual signature enforcement in the receiver before processing chat.
4. **Start the service.** Run `conduit-dev-bridge serve` in a separate terminal. Alternatively, with the launcher linked above, install the provided user unit once. Enable lingering for startup at boot without login.

   ```sh
   mkdir -p ~/.config/systemd/user
   install -m 644 systemd/conduit-dev-bridge.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now conduit-dev-bridge.service
   loginctl enable-linger "$USER"
   conduit-dev-bridge health --json
   conduit-dev-bridge status --json
   ```

5. **Configure Hermes.** Create the profile with `hermes profile create dev`. Put `CDB_API_KEY=<contents of the bridge api_key file>` in that profile's private `.env`. Merge the following `hermes_profile_config` into its `config.yaml`. Keep the dollar sign and braces so Hermes expands the key.

   ```yaml
   model:
     provider: custom
     base_url: http://127.0.0.1:8765/v1
     default: "dev"
     api_key: ${CDB_API_KEY}
   platform_toolsets:
     cli: []
     api_server: []
   no_mcp: true
   ```

   Enable Conduit for `dev` and restart the gateway.

   ```sh
   hermes -p dev plugins enable conduit_push
   hermes gateway restart
   ```

   If the plugin isn't found on a profile created without `--clone`, see [section 7](docs/SETUP.md#7-point-a-hermes-profile-at-the-bridge) for the `config.yaml` fallback. Follow [section 8](docs/SETUP.md#8-pair-and-send-a-direct-message) to pair the profile and send `ping` in a direct chat. After bridge config changes, restart the bridge with `systemctl --user restart conduit-dev-bridge.service` or restart the foreground process.

## Multiplayer and multiple bots

Review [room setup](docs/SETUP.md#9-add-multiplayer-rooms-if-you-want-them) first. On the tested Conduit plugin version (0.339.x), room setup restarted the Hermes gateway and switched room approvals to manual for every bot on the host. Add one profile per bot to the room. Set each profile's default model to its key in `bots`. For example, copy the `dev` object from your own `config.json` to a new `review` key under `bots`, change its display name, handles, webhook URL and signing file to match the second routine, then run `conduit-dev-bridge setup-prompt --bot review`. A single configured bot accepts unknown model names for compatibility. With multiple bots an unknown model gives 404.

Try `@dev ping`. A mention of the room handle, a configured alias, `@all` or `@everyone` in new messages wakes the bot. Required assignments and explicit room-lead routing also wake it. Other group turns, including chatter between peers, return `(pass)` locally. A routine can send `{"pass":true}` to abstain. Summary and compaction helpers return a short extract from the conversation for use as context. Title and follow-up helpers return `(pass)` unless a title JSON schema requests an object. The bridge recognizes schemas named `title` or with `title` as the sole property or sole required property.

## Grok Bot configuration reference

Path precedence is `--config PATH`, then `CDB_CONFIG`, then `~/.config/conduit-dev-bridge/config.json`. Unknown fields are rejected. Use a separate state directory per running service.

| Field | Meaning |
| --- | --- |
| `listen` | Nonempty list of host:port strings, default `["127.0.0.1:8765"]`. Bracket IPv6. Wildcards are refused. |
| `public_base_url` | HTTP(S) callback base. Empty or omitted uses the first listener. Use a base without credentials, query or fragment for setup. |
| `state_dir` | Required directory for `turns.sqlite3`, default in the example is `~/.local/share/conduit-dev-bridge`. |
| `api_key_file`, `reply_token_file` | Required fallback paths. Keep secrets separate. |
| `api_key_env`, `reply_token_env` | Optional host variable names. Values are trimmed. Nonempty values win over the corresponding file. Supply them to the service itself. |
| `keepalive_s` | SSE comment interval, default 10 seconds. |
| `helper_regexes` | Replacement case-insensitive system prompt patterns. Legacy `helper_patterns` also works. An empty list disables regexes. Title schemas are recognized separately. |
| `bots` | Nonempty object keyed by model ID. Setup accepts IDs matching `[a-z0-9_-]+`. |
| `display_name`, `handles` | Per-bot label and nonempty alias list, defaulting to the model ID and a list containing it. |
| `webhook_url`, `webhook_secret_file` | Per-bot delivery destination and signing file. Missing settings yield a disconnected answer. |
| `timeout_direct_s`, `timeout_group_s`, `history_messages` | Per-bot defaults of 180 seconds, 540 seconds and 30 messages. Zero history sends only the latest message and metadata. |
| `reply_token_env_var` | Per-bot Grok Bot secret name for prompt generation only. Defaults to `CONDUIT_BRIDGE_REPLY_TOKEN` for shared tokens or the corresponding bot-suffixed name for per-bot tokens. |

## Core CLI reference

See [inbox commands](docs/CONNECTORS.md#check-answer-and-cancel) for queue management and connector operations.

Every command accepts `--json`. For commands that read configuration, pass `--config PATH` after the command name. Empty `--config` and `CDB_CONFIG` values count as unset. **Behavior change:** `init` and `keygen` require `--dir` and now reject a nonempty `--config` that earlier versions ignored. Selftest uses its own temporary config. Use `conduit-dev-bridge` or `hermes conduit-bridge` before each command except standalone-only `serve`. Environment variable names match `[A-Z_][A-Z0-9_]*`.

| Command | Result |
| --- | --- |
| `init --dir DIR [--bot ID] [--display-name NAME] [--callback-url URL] --json` | Create the directory (0700), missing keys and config (0600). Lists created paths. Default bot is dev. Custom directories use DIR/state. The default config directory keeps the usual data path. |
| `keygen --dir DIR [--bot NAME] --json` | Create missing shared keys, or the named bot’s reply token with `--bot`. |
| `setup-prompt --bot ID [--display-name NAME] [--callback-url URL] [--reply-token-env NAME] [--signature-header X-CDB-Signature] [--template standard\|sensitive] [--handles h1,h2] --json` | Generate prompt, example, profile, steps and callback warnings. Only the fixed signing header `X-CDB-Signature` is supported. Flags override config defaults. Uses built-in defaults if the default file is absent. A missing file selected by `--config` or `CDB_CONFIG` is an error. |
| `serve --json` | Listen until stopped. Prints startup addresses. |
| `status --json` | Local settings, signing file presence and turn counts. |
| `health --json` | Probe each listener's public GET /healthz. |
| `turns [--limit N] [--bot ID] [--status STATUS] --json` | Recent metadata, default limit 20. |
| `turn TURN_ID --json` | Stored turn including plaintext chat. |
| `reply TURN_ID [--bot NAME] (--text TEXT \| --pass) [--url BASE] [--reply-token-env NAME] --json` | POST a manual reply. Standalone uses the named host variable in place of the configured name, then falls back to the file. |
| `purge --older-than DAYS [--dry-run] --json` | Delete finished turns older than the cutoff, or preview the count. |
| `selftest --json` | Temporary credentials, SQLite and mock webhook over loopback or local pipes. |

For a manual **Hermes plugin** reply, configure the optional plugin secret `CONDUIT_BRIDGE_REPLY_TOKEN` through Hermes. The Hermes plugin reply command can read only the declared secret `CONDUIT_BRIDGE_REPLY_TOKEN`. Use the standalone CLI for per-bot tokens, or store the bot's token under that declared name for a single-bot plugin setup. Use standalone for arbitrary host variable names or file fallback. On `setup-prompt`, the flag names the secret on the **Grok Bot** side and never reads its value.

## Grok Bot troubleshooting

- “<name> didn't answer in time” (timeout). Check the bot can reach the advertised callback base, the tunnel still points at this listener and the proxy preserves Authorization and strips any prefix. Regenerate the prompt after changing the base. Allow client timeouts longer than the bot timeouts.
- “`Couldn't reach <name> in Grok Bot. Please try again.`” (delivery failure). Check `delivery` in `turns --json` for the delivery result. Refused connections, DNS failures, redirects and HTTP 4xx responses other than 408 or 429 are definitive failures if no earlier attempt had an uncertain outcome. Verify the routine URL and signing settings.
- **401 or rejected delivery.** Use the API key for GET /v1/models and POST /v1/chat/completions, the reply token for turn callbacks and the bot-specific signing secret for the webhook. Check clock skew and raw-body verification.
- **409 on reply.** Identical retries of an accepted answer succeed. Conflicting or expired answers fail. The first late reply is retained. Startup expires old pending turns.
- **Disconnected bot or missing command.** Check `status`, the service user's file permissions and the model ID. Check plugin enablement and the Hermes SDK version. The standalone CLI remains available independently.

## Security disclosure

The CLI reads the selected config and local SQLite data, checks signing files and can create private bridge files. The explicitly started service reads host credentials and sends chat and history to the selected webhook. Health probes bridge listeners. Manual replies send the bearer token and reply to a listener or an operator-supplied URL. Selftest uses temporary local servers. SQLite retains plaintext chat. Local adapters run configured programs, which may send chat to their model providers. Protect the state directory and limit access to connector credentials. See [SECURITY.md](SECURITY.md) for scopes and transport requirements.

## Tests

Run `python3 -m unittest discover -q`, optionally `python3 -m pytest -q`, and `bin/conduit-dev-bridge selftest --json` from the checkout.

## Service settings and webhook operations

| Setting | Default | Effect |
| --- | --- | --- |
| `max_connections`, `max_pending_chats`, `reserved_callback_connections` | 64, 32, 8 | Bound connections across listeners and simultaneous chats, reserving slots for callbacks. Excess requests receive 503. |
| `max_body_bytes`, `max_reply_bytes` | 4194304, 65536 | Cap chat and callback request bodies. |
| `forward_system_messages` | false | System messages are used for routing locally. Enable to store and forward them in webhook history. |
| `wake_on_bot_mentions` | false | Optional mentions from other bots pass locally. Set globally or per bot to enable. |
| `retention_days` | unset | Purge finished turns at startup and hourly. Pending turns are excluded from maintenance. |
| Per-bot `reply_token_file`, `reply_token_env` | unset | Require a distinct credential for that bot's callbacks. Other bots retain shared-token behavior. |

The signed webhook includes latest text, bounded history, bot, turn ID, kind, room metadata, instructions and callback URLs. Turn GET limits both message lists to the bot's history setting. Raw messages returned by GET always exclude system roles. SQLite stores chat in plaintext.

For Grok Bot webhooks, use `conduit-dev-bridge turn TURN_ID --json` to inspect a late answer. A woken turn for the same bot and room (or direct chat) includes late answers received within 24 hours, once. Direct late answers are shared across all direct chats with the same bot and can appear in another direct chat. For each bot, rooms with the same name also share late answers. Group timeouts and delivery errors pass silently. Unconfirmed delivery permits callbacks until the deadline.

Generate per-bot credentials with `keygen --dir DIR --bot NAME`, configure each file, transfer it to its own routine secret, regenerate prompts and restart. Use standalone `reply TURN_ID --bot NAME --text TEXT` for manual callbacks. Preview retention with `purge --older-than 30 --dry-run --json`, then omit `--dry-run` to delete. Run `conduit-dev-bridge --version` for the package version.
