"""Core loop: one Lark message -> one turn in the thread's Orca bot chat."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any, Protocol

from pathlib import Path

from lark_bridge import cards
from lark_bridge.config import Config
from lark_bridge.lark_client import (
    MERGE_FORWARD_PLACEHOLDER,
    Attachment,
    Incoming,
    SubMessage,
    parse_content,
    share_chat_text,
)
from lark_bridge.orca import DONE_STATES, OrcaError, extract_reply
from lark_bridge.store import Store

logger = logging.getLogger(__name__)

NO_TEXT_GRACE = 30.0  # seconds to wait for text after a turn looks finished


class LarkLike(Protocol):
    async def reply_card(self, message_id: str, card: str) -> str: ...
    async def update_card(self, card_message_id: str, card: str) -> None: ...
    async def react(self, message_id: str, emoji: str) -> None: ...
    async def fetch_quoted(self, message_id: str) -> str | None: ...
    async def download(self, message_id: str, att: Attachment, dest_dir: Path) -> Path: ...
    async def chat_info(self, chat_id: str) -> tuple[str, str] | None: ...
    async def fetch_merge_forward(self, message_id: str) -> list[SubMessage]: ...


class OrcaLike(Protocol):
    async def send(self, bot: str, chat: str, subject: str, body: str) -> None: ...
    async def find_new_chat(self, bot: str, token: str) -> str: ...
    async def session_state(self, session_id: str) -> str | None: ...
    async def read_entries(self, session_id: str) -> list[dict[str, Any]]: ...


class CardUpdater:
    """Throttles patches to one card; drops no-op updates."""

    def __init__(self, lark: LarkLike, card_id: str, interval: float, clock: Callable[[], float]) -> None:
        self._lark, self._id, self._interval, self._clock = lark, card_id, interval, clock
        self._last_sent = ""
        self._last_at = 0.0

    async def update(self, card: str, force: bool = False) -> None:
        if card == self._last_sent:
            return
        if not force and self._clock() - self._last_at < self._interval:
            return
        self._last_sent, self._last_at = card, self._clock()
        await self._lark.update_card(self._id, card)


def _store_key(msg: Incoming) -> str:
    # Two Lark bots in the same group see the same message ids; keep their threads apart.
    return f"{msg.binding}:{msg.thread_key}"


_KIND_LABEL = {"image": "图片", "file": "文件", "audio": "语音", "media": "视频"}


def compose_body(
    msg: Incoming, cfg: Config, first: bool,
    files: list[tuple[Attachment, Path]] = (), failed: list[tuple[Attachment, str]] = (),
) -> str:
    who = cfg.users.get(msg.sender_open_id, msg.sender_open_id)
    where = "群聊" if msg.chat_type == "group" else "私聊"
    lines = [f"来自飞书{where}，{who}："]
    if msg.quoted_text:
        lines.append("> " + msg.quoted_text.replace("\n", "\n> "))
    if msg.text:
        lines.append(msg.text)
    if files:
        lines.append("\n附件（已下载到本机，可以直接读取）：")
        lines += [f"- {_KIND_LABEL.get(a.kind, a.kind)}：{p}" for a, p in files]
    if failed:
        lines.append("\n这些附件没下载下来：")
        lines += [f"- {_KIND_LABEL.get(a.kind, a.kind)} {a.name}：{err}" for a, err in failed]
    if first:
        lines.append(
            "\n---\n这条消息来自 lark-bridge。直接在本对话里用文字回答即可，"
            "你这一轮的文字回复会原样转发回飞书话题，不需要 orchestration reply。"
            "同一个飞书话题里的后续消息会继续发到这个对话。"
        )
    return "\n".join(lines)


class Relay:
    def __init__(
        self,
        cfg: Config,
        larks: dict[str, LarkLike],  # binding name -> Lark client
        orca: OrcaLike,
        store: Store,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.cfg, self.larks, self.orca, self.store = cfg, larks, orca, store
        self._clock, self._sleep = clock, sleep
        self._slots = asyncio.Semaphore(cfg.max_concurrent)
        self._thread_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._waiting = 0
        # Threads whose first turn is still opening a chat (not in the store yet), so an
        # un-@'d follow-up sent right after the opening @ isn't mistaken for chatter.
        self._pending: dict[str, int] = defaultdict(int)

    async def handle(self, msg: Incoming) -> None:
        try:
            await self._handle(msg)
        except Exception:
            logger.exception("unhandled error for message %s", msg.message_id)

    async def _handle(self, msg: Incoming) -> None:
        binding = self.cfg.binding(msg.binding)
        lark = self.larks[msg.binding]
        bot = binding.bot_for(msg.chat_id)
        allowed = self.cfg.allowed(binding, msg.sender_open_id)
        if not msg.mentioned:
            # Group message without an @: only follow-ups in a thread this bot is already in,
            # like Orca's Slack bots. Anything else is chatter between people; stay silent.
            in_thread = self._pending.get(_store_key(msg)) or self._active_row(msg, bot)
            if not (allowed and in_thread):
                return
        # Dedup only messages we act on, so group chatter never touches SQLite.
        if not self.store.first_time(f"{msg.binding}:{msg.message_id}", now=self._clock()):
            logger.info("[%s] duplicate event for %s, skipped", msg.binding, msg.message_id)
            return
        if not allowed:
            await lark.reply_card(
                msg.message_id,
                cards.build("denied", bot, f"你还不在 lark-bridge 白名单里。\n\n你的 open_id：`{msg.sender_open_id}`\n\n"
                            "把它加进 config.toml 的 `allowed_users` 后重启 lark-bridge。"),
            )
            return

        await lark.react(msg.message_id, "THUMBSUP")
        note = f"并发已满，前面还有 {self._waiting} 个在排队" if self._slots.locked() else "收到，马上开始"
        card_id = await lark.reply_card(msg.message_id, cards.build("queued", bot, note))
        card = CardUpdater(lark, card_id, self.cfg.card_update_interval, self._clock)

        key = _store_key(msg)
        self._pending[key] += 1
        try:
            async with self._thread_locks[key]:
                self._waiting += 1
                try:
                    await self._slots.acquire()
                finally:
                    self._waiting -= 1
                try:
                    await self._run_turn(msg, bot, card)
                finally:
                    self._slots.release()
        finally:
            self._pending[key] -= 1
            if not self._pending[key]:
                del self._pending[key]

    async def _run_turn(self, msg: Incoming, bot: str, card: CardUpdater) -> None:
        started = self._clock()
        token = f"[lb:{msg.binding}:{msg.message_id}]"
        subject = f"{token} 飞书消息"
        await card.update(cards.build("working", bot, "已转给 Orca，等待 Bot 开始…"), force=True)

        files, failed = await self._gather_inputs(msg, card, bot)
        if msg.attachments and not files and not msg.text:
            await card.update(cards.build("error", bot, "附件都没下载下来：\n" + "\n".join(
                f"- {a.name}：{err}" for a, err in failed) + "\n\n检查飞书应用是否有 `im:resource` 权限。"), force=True)
            return
        try:
            chat_id = await self._deliver(msg, bot, token, subject, files, failed)
        except OrcaError as e:
            logger.warning("deliver failed: %s", e)
            await card.update(cards.build("error", bot, f"发不进 Orca：`{e}`\n\nOrca 是否在运行？"), force=True)
            return

        self.store.put(_store_key(msg), bot, chat_id, now=self._clock())
        status, text = await self._wait_for_reply(chat_id, token, bot, card, started)
        self.store.put(_store_key(msg), bot, chat_id, now=self._clock())
        elapsed = int(self._clock() - started)
        logger.info("[%s] turn %s %s in %ss (bot=%s chat=%s, %d chars)",
                    msg.binding, msg.message_id, status, elapsed, bot, chat_id[:8], len(text))
        footer = f"Orca chat {chat_id[:8]} · {elapsed}s"
        if status == "timeout":
            body = (text + "\n\n---\n" if text else "") + "超过时限还没结束。Orca 里的会话没有被停止，可以去 Orca 查看。"
            await card.update(cards.build("timeout", bot, body, footer), force=True)
        elif status == "error":
            await card.update(cards.build("error", bot, text, footer), force=True)
        else:
            await card.update(cards.build("done", bot, text, footer), force=True)
            await self.larks[msg.binding].react(msg.message_id, "DONE")

    def _active_row(self, msg: Incoming, bot: str):
        row = self.store.get(_store_key(msg))
        if not row or row.bot != bot:
            return None
        ttl = self.cfg.idle_expire_hours
        if ttl > 0 and self._clock() - row.updated_at >= ttl * 3600:
            return None
        # A chat closed in Orca is handled in _deliver: the follow-up fails and a new chat opens.
        return row

    async def _gather_inputs(self, msg: Incoming, card: CardUpdater, bot: str):
        """Every extra Lark API call for a message happens here, off the ws thread."""
        lark = self.larks[msg.binding]
        if msg.quote_parent_id and msg.quoted_text is None:
            msg.quoted_text = await lark.fetch_quoted(msg.quote_parent_id)
        for chat_id in msg.shared_chat_ids:
            await self._enrich_shared_chat(msg, chat_id)
        if msg.merge_forward:
            await self._expand_merge_forward(msg)
        files: list[tuple[Attachment, Path]] = []
        failed: list[tuple[Attachment, str]] = []
        if msg.attachments:
            await card.update(cards.build("working", bot, f"正在下载 {len(msg.attachments)} 个附件…"), force=True)
            dest = Path(self.cfg.media_dir) / msg.binding / msg.message_id
            for att in msg.attachments:
                try:
                    # Resources inside a merge_forward belong to their own sub-message.
                    files.append((att, await lark.download(att.message_id or msg.message_id, att, dest)))
                except Exception as e:
                    logger.warning("[%s] attachment %s of %s failed: %s", msg.binding, att.key, msg.message_id, e)
                    failed.append((att, str(e)[:200]))
        return files, failed

    async def _enrich_shared_chat(self, msg: Incoming, chat_id: str) -> None:
        try:
            info = await self.larks[msg.binding].chat_info(chat_id)
        except Exception:
            logger.info("[%s] chat info for %s unavailable", msg.binding, chat_id, exc_info=True)
            info = None
        if info:  # no permission / not found: keep just the chat_id
            msg.text = msg.text.replace(share_chat_text(chat_id), share_chat_text(chat_id, *info))

    async def _expand_merge_forward(self, msg: Incoming) -> None:
        try:
            subs = await self.larks[msg.binding].fetch_merge_forward(msg.message_id)
        except Exception as e:
            logger.warning("[%s] expanding merge_forward %s failed: %s", msg.binding, msg.message_id, e)
            msg.text = msg.text.replace(
                MERGE_FORWARD_PLACEHOLDER, f"{MERGE_FORWARD_PLACEHOLDER}（展开失败：{str(e)[:200]}）")
            return
        lines = []
        for sub in subs:
            text, atts = parse_content(sub.content, sub.msg_type, sub.message_id)
            msg.attachments.extend(atts)
            if not text:
                text = "、".join(f"[{_KIND_LABEL.get(a.kind, a.kind)}]" for a in atts) or f"[{sub.msg_type}]"
            who = self.cfg.users.get(sub.sender, sub.sender) or "未知"
            when = time.strftime("%m-%d %H:%M", time.localtime(sub.create_time / 1000)) if sub.create_time else ""
            prefix = f"[{when}] {who}" if when else who
            lines.append(f"{prefix}：" + text.replace("\n", "\n    "))
        block = f"{MERGE_FORWARD_PLACEHOLDER}（共 {len(subs)} 条）：\n" + ("\n".join(lines) or "（没有子消息）")
        msg.text = msg.text.replace(MERGE_FORWARD_PLACEHOLDER, block)

    async def _deliver(self, msg: Incoming, bot: str, token: str, subject: str, files=(), failed=()) -> str:
        row = self._active_row(msg, bot)
        if row:
            try:
                await self.orca.send(bot, row.chat_id, subject, compose_body(msg, self.cfg, False, files, failed))
                return row.chat_id
            except OrcaError as e:
                logger.info("follow-up to chat %s failed (%s); opening a new chat", row.chat_id, e)
        await self.orca.send(bot, "new", subject, compose_body(msg, self.cfg, True, files, failed))
        return await self.orca.find_new_chat(bot, token)

    async def _wait_for_reply(
        self, chat_id: str, token: str, bot: str, card: CardUpdater, started: float
    ) -> tuple[str, str]:
        deadline = started + self.cfg.turn_timeout
        delivered_at: float | None = None
        seen_working = False
        text = ""
        while True:
            try:
                reply = extract_reply(await self.orca.read_entries(chat_id), token)
                state = await self.orca.session_state(chat_id)
            except OrcaError as e:
                logger.warning("poll failed for %s: %s", chat_id, e)
                reply, state = None, None
                if self._clock() > deadline:
                    return "error", f"读不到 Orca 会话状态：`{e}`"
            now = self._clock()
            if reply is not None:
                delivered_at = delivered_at or now
                text = "\n\n".join(reply)
                if state == "working":
                    seen_working = True
                finished = state in DONE_STATES or state is None
                if finished and reply and (seen_working or now - delivered_at > 3 * self.cfg.poll_interval):
                    return "done", text
                if finished and not reply and now - delivered_at > NO_TEXT_GRACE:
                    return "done", "（Bot 结束了这一轮，没有文字回复。详情见 Orca。）"
                elapsed = int(now - started)
                await card.update(cards.build("working", bot, text or "思考中…", f"已用 {elapsed}s"))
            if now > deadline:
                return "timeout", text
            await self._sleep(self.cfg.poll_interval)
