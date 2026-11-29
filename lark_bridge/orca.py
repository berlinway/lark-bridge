"""Thin async wrapper around the `orca` CLI.

Every call uses `--json` and returns parsed data. Only the commands verified
in docs/superpowers/specs/2026-11-29-lark-bridge-design.md are used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

# Env vars that tie a CLI call to the calling Orca terminal/session. A daemon
# must not inherit them, or Orca would treat the bridge as that session.
_KEEP_ORCA_VARS = {"ORCA_USER_DATA_PATH", "ORCA_CLI_BIN_DIR"}

DONE_STATES = {"done", "idle", "error", "closed", "exited"}


class OrcaError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _clean_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ORCA_") or k in _KEEP_ORCA_VARS
    }


def extract_reply(entries: list[dict[str, Any]], token: str) -> list[str] | None:
    """Assistant texts after the last user entry that carries `token`.

    Returns None when the tokened message is not in `entries` yet (not delivered).
    """
    start = None
    for i, e in enumerate(entries):
        if e.get("role") == "user" and token in (e.get("text") or ""):
            start = i
    if start is None:
        return None
    return [
        e["text"]
        for e in entries[start + 1 :]
        if e.get("role") == "assistant" and e.get("kind", "message") == "message" and e.get("text")
    ]


def find_chat_id(chats: list[dict[str, Any]], token: str) -> str | None:
    for c in chats:
        if token in (c.get("lastAsked") or "") or token in (c.get("title") or ""):
            return c["id"]
    return None


class OrcaClient:
    def __init__(self, orca_bin: str, sender: str = "lark-bridge", call_timeout: float = 60) -> None:
        self._bin = orca_bin
        self._sender = sender
        self._timeout = call_timeout

    async def _run(self, *args: str) -> Any:
        proc = await asyncio.create_subprocess_exec(
            self._bin,
            *args,
            "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_env(),
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self._timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise OrcaError("timeout", f"orca {args[0]} {args[1] if len(args) > 1 else ''} took over {self._timeout}s")
        text = out.decode().strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise OrcaError("bad_output", (text or err.decode()).strip()[:500] or f"exit {proc.returncode}")
        if not data.get("ok"):
            e = data.get("error") or {}
            raise OrcaError(e.get("code", "unknown"), e.get("message", text[:500]))
        return data.get("result")

    async def send(self, bot: str, chat: str, subject: str, body: str) -> None:
        """chat is a chat id, or "new"."""
        await self._run(
            "orchestration", "send",
            "--from", self._sender,
            "--to", f"bot:{bot}",
            "--chat", chat,
            "--type", "handoff",
            "--subject", subject,
            "--body", body,
        )

    async def list_chats(self, bot: str) -> list[dict[str, Any]]:
        result = await self._run("bot", "chats", "--bot", bot)
        return result.get("chats", [])

    async def find_new_chat(self, bot: str, token: str, attempts: int = 15, delay: float = 1.0) -> str:
        for _ in range(attempts):
            chat_id = find_chat_id(await self.list_chats(bot), token)
            if chat_id:
                return chat_id
            await asyncio.sleep(delay)
        raise OrcaError("chat_not_found", f"sent to bot:{bot} but its new chat never showed up")

    async def session_state(self, session_id: str) -> str | None:
        result = await self._run("agent", "list")
        for a in result.get("agents", []):
            if a.get("orcaSessionId") == session_id:
                return a.get("state")
        return None

    async def read_entries(self, session_id: str, limit: int = 60) -> list[dict[str, Any]]:
        result = await self._run("agent", "read", session_id, "--limit", str(limit))
        return result.get("entries", [])

    async def ping(self) -> bool:
        proc = await asyncio.create_subprocess_exec(
            self._bin, "status", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=_clean_env()
        )
        out, _ = await proc.communicate()
        return b"runtimeReachable: true" in out
