"""Housekeeping for downloaded Lark attachments."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

PRUNE_EVERY = 6 * 3600


def prune(media_dir: Path, max_age_days: float, now: float | None = None) -> int:
    """Delete files older than max_age_days (by mtime), then empty folders. Returns files removed."""
    if max_age_days <= 0 or not media_dir.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - max_age_days * 86400
    removed = 0
    for root, dirs, files in os.walk(media_dir, topdown=False):
        for name in files:
            path = Path(root) / name
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                logger.warning("could not prune %s", path, exc_info=True)
        if Path(root) != media_dir:
            try:
                Path(root).rmdir()  # only succeeds when empty
            except OSError:
                pass
    return removed


async def prune_forever(media_dir: Path, max_age_days: float) -> None:
    if max_age_days <= 0:
        return
    while True:
        n = await asyncio.to_thread(prune, media_dir, max_age_days)
        if n:
            logger.info("pruned %d downloaded attachments older than %s days", n, max_age_days)
        await asyncio.sleep(PRUNE_EVERY)
