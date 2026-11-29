# lark-bridge

Gives Orca bots a Feishu/Lark channel, using the same model as Orca's Slack integration:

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
cp config.example.toml config.toml   # set default_bot, allowed_users
cat > .env <<'EOF'
LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_DOMAIN=feishu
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

## Usage

- **Private chat:** send a message, and the bot answers inside a thread on it. Reply in that thread to keep the conversation going.
- **Group chat:** @ the Lark bot. Which Orca bot answers is set by `[chats]`; groups not listed there use `default_bot`.
- **Not on the allowlist:** you get a card showing your open_id. Add it to `allowed_users` and restart.

## Tests

```bash
uv run pytest -q
```
