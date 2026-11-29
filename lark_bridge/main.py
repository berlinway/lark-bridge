"""Entry point: python -m lark_bridge"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from lark_bridge.config import load
from lark_bridge.lark_client import LarkClient
from lark_bridge.orca import OrcaClient
from lark_bridge.relay import Relay
from lark_bridge.store import Store

logger = logging.getLogger("lark_bridge")


async def main() -> None:
    base = Path(os.environ.get("LARK_BRIDGE_HOME", Path.cwd()))
    cfg = load(base)
    orca = OrcaClient(cfg.orca_bin)
    if not await orca.ping():
        logger.warning("Orca runtime not reachable right now; messages will get an error card until it is")
    lark = LarkClient(cfg.lark_app_id, cfg.lark_app_secret, cfg.lark_domain)
    relay = Relay(cfg, lark, orca, Store(cfg.db_path))
    await lark.start(relay.handle)
    logger.info("lark-bridge up: default bot=%s, %d allowed users", cfg.default_bot, len(cfg.allowed_users))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    logger.info("lark-bridge stopping")


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())


if __name__ == "__main__":
    run()
