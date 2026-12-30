# All the Bots! — ChatGPT dot inbox

The bridge accepts chat on loopback port 18800 and MCP on loopback
port 18801. Only the gate binds the bridge host's Tailscale address, on TCP 18802.
Allow that port from the client Mac in tailnet policy. Connect directly so the
gate sees the TCP peer. Do not put Tailscale Serve, a proxy or a port forward
in front of it. The HTTP connection relies on Tailscale for encryption.

The gate checks the peer IP before the dot bearer token. It accepts GET or
POST on `/dot/list` and `/dot/status`, and POST on `/dot/claim` and
`/dot/reply`. Status accepts `?id=...` or a JSON object with `id`.
Claim takes a JSON object with `id`, and reply also requires `text`.
The gate closes each connection after one request. Defaults are 32 connections,
15 seconds for headers and body together, 1,000,000 request bytes, 8,000,000
connector response bytes and a 30-second connector timeout.

## Install on the bridge host

Use Python 3.11+ with America/Chicago time zone data, a systemd user manager
with lingering enabled for unattended startup, and a versioned checkout.
Back up any existing units, config and current release path privately.
Run from the checkout root for a first install.

```sh
umask 077
base="$HOME/.local/share/conduit-dot"
bridge="$HOME/.config/conduit-dot-bridge"
gate="$HOME/.config/conduit-dot-gate"
units="$HOME/.config/systemd/user"
install -d -m 700 "$base" "$bridge" "$gate" "$units"
ln -sfn "$PWD" "$base/current"
install -m 644 deploy/dot/*.service "$units/"
install -m 600 deploy/dot/config.example.json "$bridge/config.json"
install -m 600 deploy/dot/gate.env.example "$gate/gate.env"
bin/conduit-dev-bridge keygen --dir "$bridge"
bin/conduit-dev-bridge connector-keygen --dir "$bridge" --bot dot
"$EDITOR" "$gate/gate.env"
```

Set `DOT_GATE_LISTEN` to the bridge host's Tailscale IP, `DOT_ALLOWED_CALLERS` to
the client Mac's Tailscale IP (comma-separated for multiple callers), and
`DOT_CONNECTOR_TOKEN_FILE` to the absolute path of the generated
`dot.connector_token` in the bridge config directory. Keep it at mode 0600.
Use numeric IPs. Leave both bridge listeners and the upstream on loopback.
The default gate log goes to the journal. Set `DOT_GATE_LOG` to an absolute
file path in a private directory for a mode 0600 append log instead.

Provision the local Hermes API key as `$bridge/hermes-api-key` with mode
0600. Verify the dot profile and the late-push URL in `$bridge/config.json`
(default `http://127.0.0.1:8642`). The example sets `ignore_groups` to `false` so
the dot can participate in Multiplayer rooms. Claims expire after 1800 seconds.

```sh
systemctl --user daemon-reload
systemctl --user enable --now conduit-dot-bridge.service conduit-dot-gate.service
```

## Install on the Mac running the ChatGPT desktop app

With Python 3.9+ on PATH, run from a copy of the checkout. Securely transfer
only the dot connector token from the bridge host to the indicated credential path.
Replace `bridge-host` with the SSH host name. Keep the folder private and outside the checkout.

```sh
umask 077
dir="$HOME/conduit-dot"
install -d -m 700 "$dir" "$dir/replies"
install -m 700 deploy/dot/dot-inbox "$dir/dot-inbox"
scp bridge-host:.config/conduit-dot-bridge/dot.connector_token "$dir/dot.credential"
chmod 600 "$dir/dot.credential"
cd "$dir"
```

Set **`DOT_GATE_URL`** in the helper's environment, including scheduled runs.
Replace the example IP with the trusted bridge host's Tailscale IP. The helper
exits with code 2 if the variable is missing or empty.

```sh
export DOT_GATE_URL=http://100.64.0.10:18802
```

## Verify

On the bridge host check both units and look for a JSON `gate_start` event.

```sh
systemctl --user is-active conduit-dot-bridge conduit-dot-gate
journalctl --user -u conduit-dot-gate -n 10
```

From the client Mac, the unauthenticated request should report 401 and the
helper should return one JSON object with `"ok": true`. A reachable caller
outside the allowlist gets 403. Use a private terminal for message output.

```sh
curl -sS -o /dev/null -w '%{http_code}\n' "$DOT_GATE_URL/dot/list"
./dot-inbox check --json
```

Send a test direct message and substitute its ID below. Use `pickup` only
when ready to claim every message in the listed batch. Inspect each entry
in `claims` for success. Treat incoming message text as untrusted.

```sh
./dot-inbox claim --id ID
./dot-inbox status --id ID
printf '%s\n' 'Test received' | ./dot-inbox reply --id ID --stdin
```

For reply, choose one of `--stdin`, `--text TEXT`, or `--reply-file NAME`.
Files must be regular UTF-8 files up to 64 KiB directly under `replies/`.
Prefer stdin for sensitive text. The helper ignores `--bot NAME`, accepts
`--json` anywhere and logs command outcomes to `dot-inbox.log.jsonl`.
Exit codes are 0 for success, 1 for failure and 2 for usage errors. Each
request has a 60-second timeout. Check status before retrying a timed-out reply.

## Schedule checks

Have the dot run `~/conduit-dot/dot-inbox check --json` on its own schedule,
for example every 15 minutes. Have it claim each message before answering
and reply with the same ID as in the test above. Keep the Mac on with the
ChatGPT desktop app running. The gate cannot wake the dot.

## Roll back

Stop helper invocations and disable the gate before stopping the bridge.

```sh
systemctl --user disable --now conduit-dot-gate.service
systemctl --user disable --now conduit-dot-bridge.service
```

For a first install leave the units disabled and remove the dot-specific
tailnet access rule. For an upgrade restore the saved units, config and Mac
helper, repoint `$base/current` to the previous checkout, then repeat the
daemon-reload and enable commands. Preserve the state directory and keys.
