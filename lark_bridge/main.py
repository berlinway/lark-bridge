"""Entry point: python -m lark_bridge"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from lark_bridge import media, ws_hub
from lark_bridge.config import load
from lark_bridge.lark_client import LarkClient
from lark_bridge.orca import OrcaClient, OrcaError
from lark_bridge.relay import Relay
from lark_bridge.store import Store

logger = logging.getLogger("lark_bridge")


async def main() -> None:
    base = Path(os.environ.get("LARK_BRIDGE_HOME", Path.cwd()))
    cfg = load(base)
    orca = OrcaClient(cfg.orca_bin)
    if not await orca.ping():
        logger.warning("Orca runtime not reachable right now; messages will get an error card until it is")
    else:
        for b in cfg.bots:
            for bot in {b.orca_bot, *b.chats.values()}:
                try:
                    await orca.list_chats(bot)
                except OrcaError as e:
                    logger.warning("[%s] Orca bot %r looks missing: %s", b.name, bot, e)

    larks = {b.name: LarkClient(b.name, b.lark_app_id, b.lark_app_secret, b.lark_domain) for b in cfg.bots}
    relay = Relay(cfg, larks, orca, Store(cfg.db_path))
    ws_clients = {name: await lark.prepare(relay.handle) for name, lark in larks.items()}
    ws_hub.start(ws_clients)
    prune_task = asyncio.create_task(media.prune_forever(Path(cfg.media_dir), cfg.media_retention_days))
    logger.info("lark-bridge up: %s; max_concurrent=%d",
                ", ".join(f"{b.name}->{b.orca_bot}" for b in cfg.bots), cfg.max_concurrent)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    prune_task.cancel()
    logger.info("lark-bridge stopping")


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())


if __name__ == "__main__":
    run()
