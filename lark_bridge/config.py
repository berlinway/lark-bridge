"""Config: secrets from .env, everything else from config.toml.

Multi-bot form (one Lark app per Orca bot):

    [[bots]]
    orca_bot = "relay-ops"
    lark_app_id = "cli_aaa"
    lark_secret_env = "LARK_SECRET_RELAY_OPS"   # name of the .env var holding the secret

Legacy single-bot form still works: LARK_APP_ID / LARK_APP_SECRET in .env plus
`default_bot` and `[chats]` in config.toml.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class BotBinding:
    name: str  # unique label; store keys and logs use it
    orca_bot: str
    lark_app_id: str
    lark_app_secret: str
    lark_domain: str = "feishu"
    chats: dict[str, str] = field(default_factory=dict)  # lark chat_id -> orca bot override
    allowed_users: list[str] | None = None  # None -> use the global list

    def bot_for(self, chat_id: str) -> str:
        return self.chats.get(chat_id, self.orca_bot)


@dataclass
class Config:
    bots: list[BotBinding] = field(default_factory=list)
    allowed_users: list[str] = field(default_factory=list)  # open_ids
    users: dict[str, str] = field(default_factory=dict)  # open_id -> display name
    max_concurrent: int = 4  # global across all bots
    turn_timeout: float = 1800
    idle_expire_hours: float = 0  # <= 0: threads never expire (a closed Orca chat still reopens)
    card_update_interval: float = 1.5
    poll_interval: float = 2.0
    orca_bin: str = "/Applications/Orca.app/Contents/Resources/bin/orca"
    db_path: str = "lark-bridge.db"
    media_dir: str = "media"  # downloaded Lark images/files, per bot and message
    media_retention_days: float = 7  # delete downloads older than this; <= 0 keeps them

    def binding(self, name: str) -> BotBinding:
        for b in self.bots:
            if b.name == name:
                return b
        raise KeyError(name)

    def allowed(self, binding: BotBinding, open_id: str) -> bool:
        users = binding.allowed_users if binding.allowed_users is not None else self.allowed_users
        return open_id in users


_SCALARS = {"allowed_users", "users", "max_concurrent", "turn_timeout", "idle_expire_hours",
            "card_update_interval", "poll_interval", "orca_bin", "db_path", "media_dir", "media_retention_days"}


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


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} missing (put it in .env)")
    return value


def parse(data: dict, env_domain: str = "feishu") -> Config:
    cfg = Config(**{k: v for k, v in data.items() if k in _SCALARS})
    if "bots" in data:
        for i, b in enumerate(data["bots"]):
            for key in ("orca_bot", "lark_app_id"):
                if not b.get(key):
                    raise SystemExit(f"config.toml: bots[{i}] needs {key}")
            secret_env = b.get("lark_secret_env")
            if not secret_env:
                raise SystemExit(f"config.toml: bots[{i}] needs lark_secret_env (the .env var with its secret)")
            cfg.bots.append(BotBinding(
                name=b.get("name", b["orca_bot"]),
                orca_bot=b["orca_bot"],
                lark_app_id=b["lark_app_id"],
                lark_app_secret=_env(secret_env),
                lark_domain=b.get("lark_domain", env_domain),
                chats=b.get("chats", {}),
                allowed_users=b.get("allowed_users"),
            ))
    else:
        if not data.get("default_bot"):
            raise SystemExit("config.toml: add [[bots]] entries (or default_bot for single-bot mode)")
        cfg.bots.append(BotBinding(
            name=data["default_bot"],
            orca_bot=data["default_bot"],
            lark_app_id=_env("LARK_APP_ID"),
            lark_app_secret=_env("LARK_APP_SECRET"),
            lark_domain=env_domain,
            chats=data.get("chats", {}),
        ))
    names = [b.name for b in cfg.bots]
    apps = [b.lark_app_id for b in cfg.bots]
    if len(set(names)) != len(names):
        raise SystemExit(f"config.toml: bot names must be unique, got {names} (set `name` to tell them apart)")
    if len(set(apps)) != len(apps):
        raise SystemExit("config.toml: each [[bots]] entry needs its own Lark app (duplicate lark_app_id)")
    return cfg


def load(base_dir: Path) -> Config:
    _load_dotenv(base_dir / ".env")
    toml_path = base_dir / "config.toml"
    data = tomllib.loads(toml_path.read_text()) if toml_path.exists() else {}
    cfg = parse(data, os.environ.get("LARK_DOMAIN", "feishu"))
    if not Path(cfg.db_path).is_absolute():
        cfg.db_path = str(base_dir / cfg.db_path)
    if not Path(cfg.media_dir).is_absolute():
        cfg.media_dir = str(base_dir / cfg.media_dir)
    return cfg
