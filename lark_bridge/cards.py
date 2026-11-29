"""Lark interactive card JSON for each turn state."""

from __future__ import annotations

import json

MAX_BODY = 28000  # Lark card content limit is ~30KB

_STATES = {
    "queued": ("grey", "排队中"),
    "working": ("blue", "处理中"),
    "done": ("green", "完成"),
    "error": ("red", "出错"),
    "timeout": ("orange", "超时"),
    "denied": ("red", "无权限"),
}


def _truncate(text: str) -> str:
    if len(text) <= MAX_BODY:
        return text
    return text[:MAX_BODY] + "\n\n…（内容过长已截断，完整回答在 Orca 里）"


def build(state: str, bot: str, body: str = "", footer: str = "") -> str:
    color, label = _STATES[state]
    elements: list[dict] = []
    if body:
        elements.append({"tag": "markdown", "content": _truncate(body)})
    if footer:
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]})
    if not elements:
        elements.append({"tag": "markdown", "content": label + "…"})
    card = {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": color,
            "title": {"tag": "plain_text", "content": f"{bot} · {label}"},
        },
        "elements": elements,
    }
    return json.dumps(card, ensure_ascii=False)
