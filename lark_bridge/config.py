"""Config: secrets from .env, everything else from config.toml."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    lark_app_id: str
    lark_app_secret: str
    lark_domain: str = "feishu"
    default_bot: str = ""
    chats: dict[str, str] = field(default_factory=dict)  # lark chat_id -> bot
    allowed_users: list[str] = field(default_factory=list)  # open_ids
    users: dict[str, str] = field(default_factory=dict)  # open_id -> display name
    max_concurrent: int = 4
    turn_timeout: float = 1800
    idle_expire_hours: float = 24
    card_update_interval: float = 1.5
    poll_interval: float = 2.0
    orca_bin: str = "/Applications/Orca.app/Contents/Resources/bin/orca"
    db_path: str = "lark-bridge.db"

    def bot_for(self, chat_id: str) -> str:
        return self.chats.get(chat_id, self.default_bot)


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in ('"', "'"):
            v = v[1:].split(v[0], 1)[0]
        else:
            v = v.split(" #", 1)[0].split("\t#", 1)[0].strip()
        os.environ.setdefault(k.strip(), v)


def load(base_dir: Path) -> Config:
    _load_dotenv(base_dir / ".env")
    toml_path = base_dir / "config.toml"
    data = tomllib.loads(toml_path.read_text()) if toml_path.exists() else {}
    app_id = os.environ.get("LARK_APP_ID")
    secret = os.environ.get("LARK_APP_SECRET")
    if not app_id or not secret:
        raise SystemExit("LARK_APP_ID / LARK_APP_SECRET missing (put them in .env)")
    cfg = Config(lark_app_id=app_id, lark_app_secret=secret, lark_domain=os.environ.get("LARK_DOMAIN", "feishu"))
    for key, value in data.items():
        if hasattr(cfg, key):
            setattr(cfg, key, value)
    if not cfg.default_bot:
        raise SystemExit("config.toml: default_bot is required")
    if not Path(cfg.db_path).is_absolute():
        cfg.db_path = str(base_dir / cfg.db_path)
    return cfg
