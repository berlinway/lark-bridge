"""Core loop: one Lark message -> one turn in the thread's Orca bot chat."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any, Protocol

from lark_bridge import cards
from lark_bridge.config import Config
from lark_bridge.lark_client import Incoming
from lark_bridge.orca import DONE_STATES, OrcaError, extract_reply
from lark_bridge.store import Store

logger = logging.getLogger(__name__)

NO_TEXT_GRACE = 30.0  # seconds to wait for text after a turn looks finished


class LarkLike(Protocol):
    async def reply_card(self, message_id: str, card: str) -> str: ...
    async def update_card(self, card_message_id: str, card: str) -> None: ...
    async def react(self, message_id: str, emoji: str) -> None: ...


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


def compose_body(msg: Incoming, cfg: Config, first: bool) -> str:
    who = cfg.users.get(msg.sender_open_id, msg.sender_open_id)
    where = "群聊" if msg.chat_type == "group" else "私聊"
    lines = [f"来自飞书{where}，{who}："]
    if msg.quoted_text:
        lines.append("> " + msg.quoted_text.replace("\n", "\n> "))
    lines.append(msg.text)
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

    async def handle(self, msg: Incoming) -> None:
        try:
            await self._handle(msg)
        except Exception:
            logger.exception("unhandled error for message %s", msg.message_id)

    async def _handle(self, msg: Incoming) -> None:
        binding = self.cfg.binding(msg.binding)
        lark = self.larks[msg.binding]
        bot = binding.bot_for(msg.chat_id)
        if not self.cfg.allowed(binding, msg.sender_open_id):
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

        async with self._thread_locks[_store_key(msg)]:
            self._waiting += 1
            try:
                await self._slots.acquire()
            finally:
                self._waiting -= 1
            try:
                await self._run_turn(msg, bot, card)
            finally:
                self._slots.release()

    async def _run_turn(self, msg: Incoming, bot: str, card: CardUpdater) -> None:
        started = self._clock()
        token = f"[lb:{msg.binding}:{msg.message_id}]"
        subject = f"{token} 飞书消息"
        await card.update(cards.build("working", bot, "已转给 Orca，等待 Bot 开始…"), force=True)

        try:
            chat_id = await self._deliver(msg, bot, token, subject)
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

    async def _deliver(self, msg: Incoming, bot: str, token: str, subject: str) -> str:
        row = self.store.get(_store_key(msg))
        fresh = row and row.bot == bot and self._clock() - row.updated_at < self.cfg.idle_expire_hours * 3600
        if row and fresh:
            try:
                await self.orca.send(bot, row.chat_id, subject, compose_body(msg, self.cfg, first=False))
                return row.chat_id
            except OrcaError as e:
                logger.info("follow-up to chat %s failed (%s); opening a new chat", row.chat_id, e)
        await self.orca.send(bot, "new", subject, compose_body(msg, self.cfg, first=True))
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
