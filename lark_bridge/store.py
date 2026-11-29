"""SQLite map: Lark thread -> Orca bot chat."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass


@dataclass
class ThreadRow:
    thread_key: str
    bot: str
    chat_id: str
    updated_at: float


class Store:
    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS threads ("
            " thread_key TEXT PRIMARY KEY, bot TEXT NOT NULL,"
            " chat_id TEXT NOT NULL, updated_at REAL NOT NULL)"
        )
        self._db.commit()

    def get(self, thread_key: str) -> ThreadRow | None:
        row = self._db.execute(
            "SELECT thread_key, bot, chat_id, updated_at FROM threads WHERE thread_key = ?",
            (thread_key,),
        ).fetchone()
        return ThreadRow(*row) if row else None

    def put(self, thread_key: str, bot: str, chat_id: str, now: float | None = None) -> None:
        self._db.execute(
            "INSERT INTO threads (thread_key, bot, chat_id, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(thread_key) DO UPDATE SET bot=excluded.bot,"
            " chat_id=excluded.chat_id, updated_at=excluded.updated_at",
            (thread_key, bot, chat_id, now if now is not None else time.time()),
        )
        self._db.commit()
