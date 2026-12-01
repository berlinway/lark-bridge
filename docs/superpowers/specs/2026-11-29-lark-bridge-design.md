# lark-bridge 设计

日期：2026-11-29

## 目标

给 Orca Bot 补上飞书通道，和 Orca 的 Slack 集成同一个模型：

```
飞书 thread ──1:1── Orca bot chat（= 一个持续的 session）
```

- 飞书里新开一个 thread → 给目标 Bot 新开一个 chat。
- 同一 thread 里继续发 → 发进同一个 chat，上下文延续。
- Bot 的回答 → 回到这个飞书 thread 的状态卡片里。

## 已验证的 Orca 接口（2026-11-29 实测）

| 用途 | 命令 | 备注 |
|---|---|---|
| 新开 chat | `orca orchestration send --from lark-bridge --to bot:<name> --chat new --type handoff --subject S --body B --json` | 返回值**不含** chat id |
| 找新 chat 的 id | `orca bot chats --bot <name> --json` | 用 subject 里的唯一标记 `[lb:<id>]` 匹配 `lastAsked` |
| 续聊 | 同上，`--chat <chat_id>` | 实测上下文保留 |
| 状态 | `orca agent list --json` | chat id == `orcaSessionId`，`state` 为 working/done |
| 读回答 | `orca agent read <id> --limit N --json` | 取最后一条带标记的 user 消息之后的 assistant 消息 |

守护进程不在 Orca 终端里，必须带 `--from lark-bridge`，否则报 `no_active_sender_terminal`。

## 模块

| 文件 | 职责 |
|---|---|
| `config.py` | 读 `config.toml` + `.env` |
| `lark_client.py` | 飞书长连接收消息、发/改卡片、表情；从 larkclaw 移植 |
| `cards.py` | 拼卡片 JSON（排队中 / 运行中 / 完成 / 出错） |
| `orca.py` | 包一层 `orca` CLI，只返回结构化数据 |
| `store.py` | SQLite：飞书 thread ↔ bot chat |
| `relay.py` | 核心：鉴权、路由、并发控制、跑一轮、刷卡片 |
| `main.py` | 组装、启动 |

## thread 的定义

thread key = 消息的 `root_id`，没有则用自己的 `message_id`。
Bot 的卡片以 `reply_in_thread` 回复首条消息，用户在话题里继续说，`root_id` 就指回首条消息。

## 路由

- `config.toml` 里 `[chats]` 把飞书 `chat_id` 映射到 bot 名，没映射的用 `default_bot`。
- 群聊只在 @ 机器人时响应。

## 限制与保护

- **白名单**：只有 `allowed_users` 里的 open_id 能唤醒 Bot。不在名单里的人会收到自己的 open_id，方便加进配置。
- **全局并发上限** `max_concurrent`（默认 4），超出排队，卡片显示「排队中，前面还有 N 个」。
- **同一 thread 串行**：上一轮没结束，新消息排在后面。
- **卡片刷新节流**：同一张卡片最少间隔 `card_update_interval` 秒（默认 1.5s）。
- **单轮超时** `turn_timeout`（默认 30 分钟）：卡片标记超时，Orca 里的 session 不动。
- **闲置过期** `idle_expire_hours`（默认 24h）：thread 超过这个时间没消息，下一条消息新开 chat。
- Orca 不在线 / CLI 报错：错误写进卡片。

## 不在 MVP

`lark-bridge reply`（Bot 主动发进度/按钮/文件）、图片和文件消息、审批、主动关闭 Orca chat（CLI 暂无此命令）、额度耗尽的专门识别。

## 测试

- 单元测试：store、路由、orca 输出解析、relay（假的 orca 和 lark）。
- 手动端到端：飞书里给机器人发「你好」，确认 Bot 回复，并在同一话题里追问。

## Addendum 2026-11-30: multiple bots

- `config.toml` adds `[[bots]]`: each entry is one Lark app bound to one Orca bot (`orca_bot`, `lark_app_id`, `lark_secret_env`, plus optional `name`, `chats`, `allowed_users`, `lark_domain`). Without `[[bots]]` it falls back to the old single-bot config.
- Each Lark app is a `LarkClient`. `Incoming.binding` records which app received the message.
- **Long connections:** lark-oapi's ws client has one global event loop per module, so it can't use one thread per client. `ws_hub.py` runs that loop in a single thread and schedules every client's connect and ping on it. If one bot fails to connect, the others keep running.
- Store key = `<binding>:<thread_key>`. The token = `[lb:<binding>:<message_id>]`. Two Lark bots in the same group don't interfere.
- `max_concurrent` is a global cap across all bots.
- Validation: names must be unique and each `lark_app_id` must be unique. At startup it checks that each Orca bot exists.

## Addendum 2026-11-30: attachments, group threads, dedup, SDK upgrade

- **Attachments:** `parse_content` recognises image / file / audio / media and `img`/`media` inside a post. The relay downloads them with `im.v1.message_resource.get` to `media_dir/<binding>/<message_id>/` and lists the local paths in the message body. `orchestration send --file` only works together with `--item` and can't be attached to a chat, so the bridge passes paths instead; the bot runs on the same computer and reads them itself. If every attachment fails to download and there's no text, the card shows an error and suggests checking the `im:resource` permission.
- **Group threads:** the Lark side no longer filters messages without an @. Instead it marks `Incoming.mentioned`. The relay accepts a message without an @ only when the sender is on the allowlist and the thread already has a non-expired chat for this bot. Everything else is ignored silently.
- **Dedup:** SQLite table `seen(key=<binding>:<message_id>)`, kept for 7 days.
- **Faster event handling:** the ws callback now only parses the message. Fetching the quoted message and downloading attachments happen asynchronously in the relay, so the callback returns quickly and Lark has fewer reasons to re-send.
- **SDK:** `lark-oapi` 1.5.3 → 1.9.0 (latest stable). The ws client internals `ws_hub` relies on (module-level `loop`, `_connect`, `_ping_loop`, `_reconnect`, `_disconnect`, `_auto_reconnect`) are unchanged, and two connections in one process were verified to work. 2.0 is still a dev pre-release and is skipped.
- Missing `bot:info` is now logged as ERROR at startup, with instructions to fix it.

## Addendum 2026-11-30 (2): small fixes

- **Threads don't expire:** `idle_expire_hours` now defaults to 0, and <= 0 means threads never expire (same as Slack). If the Orca chat has actually been closed, the follow-up fails in `_deliver`, a new chat opens automatically, and the thread mapping is updated.
- **Follow-ups while a group thread is just starting:** the first message that @s the bot registers in memory in `_pending`, and is removed when the turn ends. An un-@'d follow-up from an allowlisted user that arrives while the chat is still being opened is let through because of `_pending`. It then waits on the thread lock, and once the first message has saved its mapping, it goes into the same chat.
- **Group chatter doesn't touch SQLite:** `store.first_time()` moved after the "no @ and not an active thread, so ignore silently" check.
- **media/ cleanup:** `media_retention_days` (default 7; <= 0 keeps everything). Runs at startup and every 6 hours. Deletes files by mtime, then removes empty folders.

## Addendum 2026-12-01: more message types

- `parse_content` adds:
  - `share_chat`: becomes `[分享群聊 chat_id=…]`.
  - `share_user`: becomes `[分享联系人 user_id=…]`.
  - `interactive`: recursively takes the title plus text/plain_text/lark_md/markdown nodes. It handles both the card-schema shape and the message-API shape (elements as a two-level list), skips controls such as action/button, and removes duplicates.
  - `merge_forward`: produces only the placeholder `[合并转发的聊天记录]`.
- `_on_event` still only parses. It sets `Incoming.shared_chat_ids` and `Incoming.merge_forward` and makes no network calls.
- `relay._gather_inputs` does all the extra API calls, each through `asyncio.to_thread`:
  - `chat.get` fills in the group name and description. On failure it silently keeps just the chat_id.
  - `message.get(merge_forward id)` returns the sub-messages. The parent is dropped and the rest are sorted by `create_time` ascending. Each one is parsed with `parse_content`, and the placeholder is replaced with `[time] sender: text`. Attachments in sub-messages go into `msg.attachments`; `Attachment.message_id` records the sub-message id, and downloads use that id. If expansion fails, the message is still delivered, with a note that expansion failed.
- `fetch_quoted` goes through `extract_text` → `parse_content`, so quoted messages pick up the new types automatically.
