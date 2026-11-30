"""Run several Lark long connections in one process.

lark_oapi.ws.client keeps a single module-level event loop and its
`Client.start()` blocks on it, so two clients in two threads would both try
to run the same loop and crash. Instead, one thread runs that loop and every
client's connect + ping loop is scheduled on it. This mirrors
`Client.start()` and depends on its private methods (verified on lark-oapi 1.9.0;
the version is pinned, so re-run the two-connection check before upgrading).
"""

from __future__ import annotations

import asyncio
import logging
import threading

import lark_oapi as lark
from lark_oapi.ws import client as ws_module
from lark_oapi.ws.exception import ClientException

logger = logging.getLogger(__name__)


async def _start_one(name: str, client: lark.ws.Client) -> None:
    try:
        await client._connect()
    except ClientException as e:
        # Bad credentials or a misconfigured app: log it, keep the other bots up.
        logger.error("[%s] Lark connect failed: %s", name, e)
        return
    except Exception as e:
        logger.error("[%s] Lark connect failed, will retry: %s", name, e)
        await client._disconnect()
        if client._auto_reconnect:
            await client._reconnect()
    ws_module.loop.create_task(client._ping_loop())
    logger.info("[%s] Lark long connection up", name)


def start(clients: dict[str, lark.ws.Client]) -> threading.Thread:
    loop = ws_module.loop

    def run() -> None:
        asyncio.set_event_loop(loop)
        for name, client in clients.items():
            loop.create_task(_start_one(name, client))
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True, name="lark-ws")
    t.start()
    return t
