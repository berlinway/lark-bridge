"""Feishu/Lark side: long connection in, cards out. Ported from larkclaw."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageReactionRequest,
    CreateMessageReactionRequestBody,
    Emoji,
    GetMessageRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.core.enum import AccessTokenType, HttpMethod
from lark_oapi.core.model.base_request import BaseRequest

logger = logging.getLogger(__name__)

_OFFLINE_MSG_THRESHOLD_SECS = 60


@dataclass
class Incoming:
    binding: str  # name of the BotBinding (Lark app) that received it
    thread_key: str  # root_id of the thread, or this message's id if it starts one
    chat_id: str
    chat_type: str  # "p2p" | "group"
    message_id: str
    sender_open_id: str
    text: str
    quoted_text: str | None = None


MessageHandler = Callable[[Incoming], Awaitable[None]]


def extract_text(content: str, msg_type: str) -> str | None:
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return None
    if msg_type == "text":
        text = data.get("text", "")
    elif msg_type == "post":
        lang = data.get("zh_cn") or data.get("en_us") or data
        parts = [lang.get("title", "")] if lang.get("title") else []
        for para in lang.get("content", []) or []:
            line = " ".join(e.get("text", "") for e in para if e.get("tag") in ("text", "a", "code_block"))
            if line.strip():
                parts.append(line)
        text = "\n".join(parts)
    else:
        return None
    text = re.sub(r"@_user_\w+\s*", "", text).strip()
    return text or None


def thread_key_of(message_id: str, root_id: str | None) -> str:
    return root_id or message_id


class LarkClient:
    def __init__(self, name: str, app_id: str, app_secret: str, domain: str = "feishu") -> None:
        self.name = name
        self._app_id = app_id
        self._app_secret = app_secret
        self._domain = lark.FEISHU_DOMAIN if domain == "feishu" else lark.LARK_DOMAIN
        self._client = (
            lark.Client.builder().app_id(app_id).app_secret(app_secret).domain(self._domain).build()
        )
        self._handler: MessageHandler | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.bot_open_id: str | None = None

    # ---- inbound ----

    async def prepare(self, handler: MessageHandler) -> Any:
        """Fetch bot identity and return a ws client; ws_hub runs it."""
        self._handler = handler
        self._loop = asyncio.get_running_loop()
        self.bot_open_id = await asyncio.to_thread(self._fetch_bot_open_id)
        if not self.bot_open_id:
            logger.warning("[%s] bot open_id unknown: group messages will be ignored (needs bot:info permission)", self.name)
        events = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_event)
            .register_p2_im_message_message_read_v1(lambda _d: None)
            .register_p2_im_message_reaction_created_v1(lambda _d: None)
            .register_p2_im_message_reaction_deleted_v1(lambda _d: None)
            .build()
        )
        return lark.ws.Client(
            self._app_id, self._app_secret, event_handler=events,
            log_level=lark.LogLevel.INFO, domain=self._domain,
        )

    def _fetch_bot_open_id(self) -> str | None:
        try:
            req = (
                BaseRequest.builder().http_method(HttpMethod.GET).uri("/open-apis/bot/v3/info")
                .token_types({AccessTokenType.TENANT}).build()
            )
            resp = self._client.request(req)
            if not resp.success():
                logger.warning("bot info failed: %s", resp.msg)
                return None
            return json.loads(resp.raw.content).get("bot", {}).get("open_id")
        except Exception:
            logger.warning("bot info error", exc_info=True)
            return None

    def _on_event(self, data: Any) -> None:
        try:
            msg = data.event.message
            sender = data.event.sender.sender_id.open_id
            if time.time() - int(msg.create_time) / 1000 > _OFFLINE_MSG_THRESHOLD_SECS:
                logger.info("dropping stale message %s", msg.message_id)
                return
            chat_type = msg.chat_type or ""
            if chat_type == "group" and not self._mentions_me(msg):
                return
            text = extract_text(msg.content, msg.message_type)
            if text is None:
                logger.info("ignoring %s message %s", msg.message_type, msg.message_id)
                return
            quoted = None
            # A reply that isn't inside a thread quotes a message we should pass along.
            if msg.parent_id and not msg.thread_id:
                quoted = self._fetch_text(msg.parent_id)
            incoming = Incoming(
                binding=self.name,
                thread_key=thread_key_of(msg.message_id, msg.root_id),
                chat_id=msg.chat_id, chat_type=chat_type, message_id=msg.message_id,
                sender_open_id=sender, text=text, quoted_text=quoted,
            )
            logger.info("[%s] message %s from %s thread=%s: %s", self.name, msg.message_id, sender, incoming.thread_key, text[:80])
            assert self._loop and self._handler
            asyncio.run_coroutine_threadsafe(self._handler(incoming), self._loop)
        except Exception:
            logger.exception("error handling Lark event")

    def _mentions_me(self, msg: Any) -> bool:
        if not self.bot_open_id:
            return False
        return any(getattr(getattr(m, "id", None), "open_id", None) == self.bot_open_id for m in msg.mentions or [])

    def _fetch_text(self, message_id: str) -> str | None:
        try:
            resp = self._client.im.v1.message.get(GetMessageRequest.builder().message_id(message_id).build())
            if not resp.success() or not resp.data or not resp.data.items:
                return None
            item = resp.data.items[0]
            return extract_text(item.body.content, item.msg_type) or f"[{item.msg_type}]"
        except Exception:
            logger.warning("fetch quoted message failed", exc_info=True)
            return None

    # ---- outbound ----

    async def reply_card(self, message_id: str, card: str) -> str:
        def call() -> str:
            req = (
                ReplyMessageRequest.builder().message_id(message_id)
                .request_body(
                    ReplyMessageRequestBody.builder().msg_type("interactive").content(card)
                    .reply_in_thread(True).build()
                ).build()
            )
            resp = self._client.im.v1.message.reply(req)
            if not resp.success():
                raise RuntimeError(f"Lark reply failed: {resp.code} {resp.msg}")
            return resp.data.message_id

        return await asyncio.to_thread(call)

    async def update_card(self, card_message_id: str, card: str) -> None:
        def call() -> None:
            req = (
                PatchMessageRequest.builder().message_id(card_message_id)
                .request_body(PatchMessageRequestBody.builder().content(card).build()).build()
            )
            resp = self._client.im.v1.message.patch(req)
            if not resp.success():
                logger.warning("card update failed: %s %s", resp.code, resp.msg)

        await asyncio.to_thread(call)

    async def react(self, message_id: str, emoji: str) -> None:
        def call() -> None:
            req = (
                CreateMessageReactionRequest.builder().message_id(message_id)
                .request_body(
                    CreateMessageReactionRequestBody.builder()
                    .reaction_type(Emoji.builder().emoji_type(emoji).build()).build()
                ).build()
            )
            resp = self._client.im.v1.message_reaction.create(req)
            if not resp.success():
                logger.warning("reaction failed: %s %s", resp.code, resp.msg)

        await asyncio.to_thread(call)
