import pytest

from lark_bridge.config import parse


def test_legacy_single_bot(monkeypatch):
    monkeypatch.setenv("LARK_APP_ID", "cli_a")
    monkeypatch.setenv("LARK_APP_SECRET", "s")
    cfg = parse({"default_bot": "ops", "chats": {"oc_1": "coder"}, "allowed_users": ["ou_1"]})
    [b] = cfg.bots
    assert (b.name, b.orca_bot, b.lark_app_id, b.lark_app_secret) == ("ops", "ops", "cli_a", "s")
    assert b.bot_for("oc_1") == "coder" and b.bot_for("oc_2") == "ops"
    assert cfg.allowed(b, "ou_1")


def test_multi_bot(monkeypatch):
    monkeypatch.setenv("SEC_A", "sa")
    monkeypatch.setenv("SEC_B", "sb")
    cfg = parse({"max_concurrent": 3, "bots": [
        {"orca_bot": "ops", "lark_app_id": "cli_a", "lark_secret_env": "SEC_A"},
        {"orca_bot": "coder", "lark_app_id": "cli_b", "lark_secret_env": "SEC_B", "allowed_users": []},
    ]})
    assert [(b.name, b.lark_app_secret) for b in cfg.bots] == [("ops", "sa"), ("coder", "sb")]
    assert cfg.max_concurrent == 3
    assert cfg.bots[1].allowed_users == []


def test_two_lark_apps_on_same_orca_bot_need_names(monkeypatch):
    monkeypatch.setenv("S", "x")
    bots = [{"orca_bot": "ops", "lark_app_id": "cli_a", "lark_secret_env": "S"},
            {"orca_bot": "ops", "lark_app_id": "cli_b", "lark_secret_env": "S"}]
    with pytest.raises(SystemExit, match="unique"):
        parse({"bots": bots})
    bots[1]["name"] = "ops-2"
    assert [b.name for b in parse({"bots": bots}).bots] == ["ops", "ops-2"]


def test_duplicate_lark_app_rejected(monkeypatch):
    monkeypatch.setenv("S", "x")
    with pytest.raises(SystemExit, match="own Lark app"):
        parse({"bots": [
            {"orca_bot": "ops", "lark_app_id": "cli_a", "lark_secret_env": "S"},
            {"orca_bot": "coder", "lark_app_id": "cli_a", "lark_secret_env": "S"},
        ]})


def test_missing_secret_env(monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(SystemExit, match="NOPE"):
        parse({"bots": [{"orca_bot": "ops", "lark_app_id": "cli_a", "lark_secret_env": "NOPE"}]})
