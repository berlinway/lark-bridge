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
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, at REAL NOT NULL)"
        )
        self._db.commit()

    def first_time(self, key: str, now: float | None = None) -> bool:
        """Record `key`; False if it was recorded before (a redelivered event)."""
        now = now if now is not None else time.time()
        # Keep the table small: Lark only redelivers within minutes.
        self._db.execute("DELETE FROM seen WHERE at < ?", (now - 7 * 86400,))
        cur = self._db.execute("INSERT OR IGNORE INTO seen (key, at) VALUES (?, ?)", (key, now))
        self._db.commit()
        return cur.rowcount == 1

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
