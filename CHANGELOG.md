# Changelog

## 1.3.0 (unreleased)

- Keep Devin replies after explicitly rejected local searches, block access to overflow files and retry guard failures once in a fresh session without tools. Recognize Devin’s MCP wrapper for allowed read-only gbrain calls. Direct and group waits report adapter failures immediately and keep waiting through pull bot approval requests.

- Prepare the All the Bots! public release with setup guides for each assistant and group participation enabled in the deployment examples. The dot helper now requires `DOT_GATE_URL`.
- Add bounded inline waits for inbox bots, shorter notices and plain replies. Late room answers appear on a later turn of that bot in the same room. Bot Chat push handles direct replies only.
- Devin inbox adapters can opt into Ask mode, normal user configuration, filtered one-time read permissions and persistent sessions per conversation. Confined mode remains the default.

- Devin now answers directly with its normal agent by default. A private per-run config denies all tools and skips user hooks and imported context while preserving the existing login.
- Limit Codex adapter options and disable shell and other tools even when `adapter_allow_writes` is set.
- Keep stdio MCP sessions open across SQLite errors, report temporary failures by request ID and skip blank lines.
- Track delivery reservation owners so bridge startup preserves reservations held by live processes.
- Allow private and loopback event callbacks by default with `events_allow_private`. Reject mixed public and private DNS results and require HTTPS for public callbacks.
- Restrict connector listeners and OAuth issuer hosts to private networks and loopback. Status reports each listener's scope.
- Add local stdio MCP with per-bot identity, shared inbox tools and audit history.
- Add read-only Codex and generic command adapters. Daemons keep retrying saved replies with capped backoff.
- Keep delivery markers out of queued chat and helper processing, skip standalone bot pushes, warn about shared profiles and log failures without message content.

## 1.2.0

- Durable SQLite inboxes support claims, progress updates, cancellation, and next-turn answer delivery.
- A separate MCP listener supports per-bot bearer credentials, OAuth authorization code with PKCE, and signed event subscriptions.
- Local Claude Code and Devin ACP adapters, inbox administration, audit commands, and connector selftests are included.

## 1.1.0 — release fixes

The package retains version 1.1.0 for compatibility with the current manifest and catalog draft.

- Accept callbacks after uncertain webhook delivery. Direct late answers are shared across all direct chats with the same bot and can appear in another direct chat. For each bot, rooms with the same name also share late answers.
- Isolate optional per-bot callback credentials, reserve callback capacity and lock the serving state directory.
- Exclude system messages by default, bound callback history and suppress optional bot-to-bot mentions.
- Title schemas take precedence in Conduit and discussion prompts. Both contexts bypass regex helpers.
- Handle housekeeping, structured titles, unsupported attachments and invalid request bodies locally.
- Add request status logging, configurable retention, permission diagnostics, receiver acceptance checks and private-network setup instructions.
