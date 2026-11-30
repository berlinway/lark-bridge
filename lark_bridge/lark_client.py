"""Feishu/Lark side: long connection in, cards out. Ported from larkclaw."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageReactionRequest,
    CreateMessageReactionRequestBody,
    Emoji,
    GetMessageRequest,
    GetMessageResourceRequest,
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
class Attachment:
    kind: str  # "image" | "file" | "audio" | "media"
    key: str  # image_key / file_key
    name: str  # file name to save as

    @property
    def resource_type(self) -> str:
        # message_resource API only knows "image" and "file" (file covers audio/video)
        return "image" if self.kind == "image" else "file"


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
    mentioned: bool = True  # group: was this bot @-mentioned
    attachments: list[Attachment] = field(default_factory=list)
    quote_parent_id: str | None = None  # quoted (non-thread) parent to fetch


MessageHandler = Callable[[Incoming], Awaitable[None]]

_AT_PLACEHOLDER = re.compile(r"@_user_\w+\s*")


def parse_content(content: str, msg_type: str, message_id: str = "") -> tuple[str, list[Attachment]]:
    """Text and attachments of a message. Unsupported types give ("", [])."""
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return "", []
    text, atts = "", []
    if msg_type == "text":
        text = data.get("text", "")
    elif msg_type == "post":
        lang = data.get("zh_cn") or data.get("en_us") or data
        parts = [lang.get("title", "")] if lang.get("title") else []
        for para in lang.get("content", []) or []:
            words = []
            for e in para:
                tag = e.get("tag")
                if tag in ("text", "a", "code_block"):
                    words.append(e.get("text", ""))
                elif tag == "img" and e.get("image_key"):
                    atts.append(Attachment("image", e["image_key"], f"image-{len(atts) + 1}.png"))
                elif tag == "media" and e.get("file_key"):
                    atts.append(Attachment("media", e["file_key"], f"video-{len(atts) + 1}.mp4"))
            line = " ".join(w for w in words if w)
            if line.strip():
                parts.append(line)
        text = "\n".join(parts)
    elif msg_type == "image" and data.get("image_key"):
        atts.append(Attachment("image", data["image_key"], "image.png"))
    elif msg_type == "file" and data.get("file_key"):
        atts.append(Attachment("file", data["file_key"], data.get("file_name") or "file"))
    elif msg_type == "audio" and data.get("file_key"):
        atts.append(Attachment("audio", data["file_key"], "audio.opus"))
    elif msg_type == "media" and data.get("file_key"):
        atts.append(Attachment("media", data["file_key"], data.get("file_name") or "video.mp4"))
    return _AT_PLACEHOLDER.sub("", text).strip(), atts


def extract_text(content: str, msg_type: str) -> str | None:
    text, _ = parse_content(content, msg_type)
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
            logger.error("[%s] could not read this Lark bot's open_id, so @mentions in groups can't be detected and "
                         "group messages will be ignored. Grant the app the bot:info permission "
                         "(获取机器人信息) and publish a new version.", self.name)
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
        # Runs on the ws thread: parse and hand off fast; network calls happen in the relay.
        try:
            msg = data.event.message
            sender = data.event.sender.sender_id.open_id
            if time.time() - int(msg.create_time) / 1000 > _OFFLINE_MSG_THRESHOLD_SECS:
                logger.info("[%s] dropping stale message %s", self.name, msg.message_id)
                return
            text, atts = parse_content(msg.content, msg.message_type, msg.message_id)
            if not text and not atts:
                logger.info("[%s] ignoring %s message %s", self.name, msg.message_type, msg.message_id)
                return
            chat_type = msg.chat_type or ""
            incoming = Incoming(
                binding=self.name,
                thread_key=thread_key_of(msg.message_id, msg.root_id),
                chat_id=msg.chat_id, chat_type=chat_type, message_id=msg.message_id,
                sender_open_id=sender, text=text,
                mentioned=chat_type != "group" or self._mentions_me(msg),
                attachments=atts,
                # A reply outside a thread quotes a message worth passing along.
                quote_parent_id=msg.parent_id if msg.parent_id and not msg.thread_id else None,
            )
            logger.info("[%s] message %s from %s thread=%s mentioned=%s atts=%d: %s", self.name, msg.message_id,
                        sender, incoming.thread_key, incoming.mentioned, len(atts), text[:80])
            assert self._loop and self._handler
            asyncio.run_coroutine_threadsafe(self._handler(incoming), self._loop)
        except Exception:
            logger.exception("[%s] error handling Lark event", self.name)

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

    async def fetch_quoted(self, message_id: str) -> str | None:
        return await asyncio.to_thread(self._fetch_text, message_id)

    async def download(self, message_id: str, att: Attachment, dest_dir: Path) -> Path:
        def call() -> Path:
            req = (
                GetMessageResourceRequest.builder().message_id(message_id)
                .file_key(att.key).type(att.resource_type).build()
            )
            resp = self._client.im.v1.message_resource.get(req)
            if not resp.success():
                raise RuntimeError(f"download failed: {resp.code} {resp.msg}")
            dest_dir.mkdir(parents=True, exist_ok=True)
            name = Path(resp.file_name or att.name).name or att.name
            path = dest_dir / name
            n = 1
            while path.exists():
                path = dest_dir / f"{Path(name).stem}-{n}{Path(name).suffix}"
                n += 1
            path.write_bytes(resp.file.read())
            return path

        return await asyncio.to_thread(call)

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
