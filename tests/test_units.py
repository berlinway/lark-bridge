import json

from lark_bridge import cards
from lark_bridge.lark_client import extract_text, parse_content, thread_key_of
from lark_bridge.orca import extract_reply, find_chat_id
from lark_bridge.store import Store

# Shapes copied from real `orca agent read --json` / `orca bot chats --json` output (2026-11-29).
ENTRIES = [
    {"kind": "message", "role": "user", "text": "──── From: LARK-BRIDGE ────\nSubject: [lb:om_1] 飞书消息\n你好"},
    {"kind": "message", "role": "assistant", "text": "pong"},
    {"kind": "message", "role": "user", "text": "Subject: [lb:om_2] 飞书消息\n追问"},
    {"kind": "tool", "role": "assistant", "text": "ran ls"},
    {"kind": "message", "role": "assistant", "text": "pong 对"},
]


def test_extract_reply_takes_text_after_tokened_message():
    assert extract_reply(ENTRIES, "[lb:om_1]") == ["pong", "pong 对"]
    assert extract_reply(ENTRIES, "[lb:om_2]") == ["pong 对"]


def test_extract_reply_none_when_not_delivered():
    assert extract_reply(ENTRIES, "[lb:om_3]") is None


def test_find_chat_id_by_token():
    chats = [
        {"id": "a", "title": "Home", "lastAsked": "hello"},
        {"id": "b", "title": "x", "lastAsked": "Subject: [lb:om_7] 飞书消息"},
    ]
    assert find_chat_id(chats, "[lb:om_7]") == "b"
    assert find_chat_id(chats, "[lb:om_8]") is None


def test_extract_text_strips_mentions():
    assert extract_text(json.dumps({"text": "@_user_1 你好"}), "text") == "你好"
    assert extract_text("{}", "image") is None


def test_extract_text_post():
    post = {"zh_cn": {"title": "T", "content": [[{"tag": "text", "text": "a"}, {"tag": "at", "user_id": "x"}]]}}
    assert extract_text(json.dumps(post), "post") == "T\na"


def test_thread_key():
    assert thread_key_of("om_2", "om_1") == "om_1"
    assert thread_key_of("om_1", None) == "om_1"


def test_card_truncates_long_body():
    c = json.loads(cards.build("done", "ops", "x" * 40000))
    assert len(c["elements"][0]["content"]) < 29000


def test_store_roundtrip(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    assert s.get("t") is None
    s.put("t", "ops", "c1", now=1)
    s.put("t", "ops", "c2", now=2)
    row = s.get("t")
    assert (row.chat_id, row.updated_at) == ("c2", 2)


def test_dotenv_strips_inline_comments(tmp_path, monkeypatch):
    from lark_bridge.config import _load_dotenv

    for k in ("A1", "A2", "A3"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / ".env").write_text('A1=feishu  # comment\nA2="x # y"\nA3=plain\n')
    _load_dotenv(tmp_path / ".env")
    import os

    assert (os.environ["A1"], os.environ["A2"], os.environ["A3"]) == ("feishu", "x # y", "plain")


def test_parse_image_file_and_post_with_image():
    text, atts = parse_content(json.dumps({"image_key": "img_1"}), "image")
    assert text == "" and [(a.kind, a.key, a.resource_type) for a in atts] == [("image", "img_1", "image")]
    _, atts = parse_content(json.dumps({"file_key": "f_1", "file_name": "app.log"}), "file")
    assert [(a.kind, a.name, a.resource_type) for a in atts] == [("file", "app.log", "file")]
    post = {"zh_cn": {"content": [[{"tag": "text", "text": "报错如下"}], [{"tag": "img", "image_key": "img_2"}]]}}
    text, atts = parse_content(json.dumps(post), "post")
    assert text == "报错如下" and [a.key for a in atts] == ["img_2"]


def test_store_first_time(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    assert s.first_time("ops:om_1", now=100) is True
    assert s.first_time("ops:om_1", now=101) is False
    assert s.first_time("ops:om_1", now=100 + 8 * 86400) is True  # pruned after a week
