# lark-bridge

Gives Orca bots a Feishu/Lark channel, using the same model as Orca's Slack integration. **One Lark app per Orca bot**, so the avatar shows who is answering. One process can run several pairs:

```
Lark thread ──1:1── Orca bot chat (a session that keeps context)
```

- A new message starts a thread, and the bot gets a new chat.
- Replies in that thread go to the same chat.
- The bot's answer is written into a card in the thread.

Design: `docs/superpowers/specs/2026-11-29-lark-bridge-design.md`

## Run

```bash
uv sync
cp config.example.toml config.toml   # fill in [[bots]] and allowed_users
cat > .env <<'EOF'
LARK_SECRET_RELAY_OPS=xxx   # one secret per [[bots]] entry, named by its lark_secret_env
LARK_SECRET_CODER=yyy
EOF
uv run python -m lark_bridge
```

Requirements:
- Orca is running. Check with `orca status`.
- The Lark app has the bot capability, long-connection event subscription, and `im.message.receive_v1`.

## Run as a service (macOS)

```bash
sed -e "s|__REPO__|$PWD|g" -e "s|__HOME__|$HOME|g" deploy/com.lark-bridge.plist > ~/Library/LaunchAgents/com.lark-bridge.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.lark-bridge.plist
tail -f ~/Library/Logs/lark-bridge.log
```

Stop it with `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.lark-bridge.plist`

## Adding a bot

1. Create an Orca bot in Orca (for example `coder`).
2. Create a custom app in the Lark Open Platform: turn on the bot capability; under Events, choose "long connection" and subscribe to `im.message.receive_v1`; add permissions `im:message`, `im:message:send_as_bot`, `im:message.reactions:write`, `im:resource` (to download images and files), `bot:info` (without it, group messages are all ignored), and optionally `im:chat:readonly` (to fill in the group name for shared group cards); publish it.
3. Add a `[[bots]]` entry to `config.toml` and put its secret in `.env`.
4. Restart lark-bridge. The startup log shows `<name>->` followed by the Orca bot, and warns if that Orca bot doesn't exist.

The concurrency cap `max_concurrent` applies across all bots.

## Usage

- **Private chat:** send a message, and the bot answers inside a thread on it. Reply in that thread to keep the conversation going.
- **Group chat:** @ the Lark bot you want to start a thread. **Follow-ups in that thread don't need an @**, the same as Slack bots in Orca. Threads don't expire by default (`idle_expire_hours = 0`). If several Lark bots are in the same group, each runs its own threads and sessions, independent of the others.
- **Images / files / voice / video:** the bridge downloads them to `media/<bot>/<message_id>/` and puts the local paths in the message, so the bot opens them directly (Claude can read images). Images inside rich-text posts are supported too. Downloads are deleted after 7 days by default (`media_retention_days`).
- **Forwarded chat history (merge_forward):** expanded into individual messages in time order, with sender names, and passed to the bot. Images and files inside them are downloaded too.
- **Cards (alerts / tickets / approvals):** the title and the body text / markdown are extracted. Buttons and other controls are skipped.
- **Shared group cards / contact cards:** passed as `[分享群聊 chat_id=…]` / `[分享联系人 user_id=…]`. If the app has `im:chat:readonly`, the group name and description are filled in automatically.
- **Lark re-sending an event** doesn't make the bot run the same turn twice (processed message_ids are recorded in SQLite).
- **Not on the allowlist:** you get a card showing your open_id. Add it to `allowed_users` and restart.

## Tests

```bash
uv run pytest -q
```
