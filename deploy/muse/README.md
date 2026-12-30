# All the Bots! — Muse inbox

The bridge queues direct messages and addressed Multiplayer turns for Muse.
The example sets `ignore_groups` to `false` to enable room participation.
On the gate host, Tailscale Serve forwards TCP 18768 to 127.0.0.1:18769 with
PROXY v2. The gate checks the caller's node tags with Tailscale whois and
exposes only the Muse list, claim, reply and status endpoints. It sends the
Muse connector credential to the bridge host over the tailnet.

The gate accepts only PROXY v2 and checks tags before reading HTTP. It caches
whois results for 30 seconds, so tag changes can take that long to apply.
The gate closes excess connections immediately (default 32 concurrent, set
`MUSE_GATE_MAX_CONNECTIONS` to adjust). The PROXY header, admission check
and HTTP request including the body share a 15-second deadline.

Use a trusted gate host. A local process can forge a PROXY
header. Restrict access to the bridge host's connector port to the gate host in the
tailnet policy. Use numeric private or loopback upstream addresses only.
Both hosts need Python 3.11+, systemd user managers and Tailscale. The gate
also needs the America/Chicago time zone database.

## Install

On each host, run from a versioned release checkout. Set the role to
`bridge` on the bridge host or `gate` on the gate host. Keep the prior checkout
and back up existing configuration and units privately before upgrading.

```sh
role=bridge   # use gate on the gate host
unit=conduit-muse-$role.service
cfg="$HOME/.config/conduit-muse-$role"
base="$HOME/.local/share/conduit-muse"
install -d -m 700 "$base" "$cfg" "$HOME/.config/systemd/user"
ln -sfn "$PWD" "$base/current"
install -m 644 "deploy/muse/$unit" "$HOME/.config/systemd/user/$unit"
systemctl --user daemon-reload
```

On the bridge host, replace the example connector address in [config.example.json](config.example.json)
with the bridge host's Tailscale IP in the installed copy. Keep the chat listener on loopback.

```sh
install -m 600 deploy/muse/config.example.json "$cfg/config.json"
"$EDITOR" "$cfg/config.json"
bin/conduit-dev-bridge keygen --dir "$cfg"
bin/conduit-dev-bridge connector-keygen --dir "$cfg" --bot muse
systemctl --user enable --now "$unit"
```

On the gate host, securely copy only the bridge host's Muse connector token into
`$cfg/muse.connector_token` with mode 0600. Set the same bridge host IP and port
and the absolute local token path in the installed [gate.env](gate.env.example).
Check for existing Serve rules before assigning TCP 18768.

```sh
install -m 600 deploy/muse/gate.env.example "$cfg/gate.env"
"$EDITOR" "$cfg/gate.env"
systemctl --user enable --now "$unit"
tailscale serve status
tailscale serve --bg --tcp=18768 --proxy-protocol=2 tcp://127.0.0.1:18769
```

Replace `gate-host` with the gate's tailnet name. From a node with `tag:muse`,
check the HTTP status without printing messages.

```sh
curl -sS -o /dev/null -w '%{http_code}\n' http://gate-host:18768/muse/list
```

Expect 200 for Muse and 403 for untagged callers that can reach the gate.
Have Muse poll `/muse/list` from the tagged node, POST JSON with `id` to
`/muse/claim`, then POST `id` and `text` to `/muse/reply` after a successful claim.
For unattended startup ensure the service accounts have user lingering enabled.

## Roll back

On the gate host remove only the Muse rule and restore any previous rule.

```sh
tailscale serve --tcp=18768 off
```

On each host with the role variables above, disable the new unit. For an
upgrade, restore the saved config and unit, then run the remaining commands
with the prior release path. For a first install, leave the unit disabled.
Preserve the state directory and credentials.

```sh
systemctl --user disable --now "$unit"
# Upgrades only, after restoring files
ln -sfn /path/to/previous/release "$base/current"
systemctl --user daemon-reload
systemctl --user enable --now "$unit"
```
