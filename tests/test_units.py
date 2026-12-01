import pytest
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



def test_parse_share_chat_and_share_user():
    assert parse_content(json.dumps({"chat_id": "oc_123"}), "share_chat") == ("[分享群聊 chat_id=oc_123]", [])
    assert parse_content(json.dumps({"user_id": "ou_9"}), "share_user") == ("[分享联系人 user_id=ou_9]", [])


def test_parse_interactive_card_schema_with_nesting():
    card = {
        "header": {"title": {"tag": "plain_text", "content": "【P1】支付成功率下跌"}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "**服务**：pay-gateway"},
             "fields": [{"is_short": True, "text": {"tag": "lark_md", "content": "成功率 92%"}}]},
            {"tag": "column_set", "columns": [{"elements": [{"tag": "markdown", "content": "持续 5 分钟"}]}]},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "来自 Prometheus"}]},
            {"tag": "action", "actions": [{"tag": "button", "text": {"tag": "plain_text", "content": "认领"}}]},
        ],
    }
    text, atts = parse_content(json.dumps(card), "interactive")
    assert text.splitlines() == ["【P1】支付成功率下跌", "**服务**：pay-gateway", "成功率 92%", "持续 5 分钟", "来自 Prometheus"]
    assert atts == []


def test_parse_interactive_message_api_shape():
    # What message.get / forwarded cards look like: top-level title, elements as rows of nodes.
    card = {"title": "工单 #4521 待审批", "elements": [[{"tag": "text", "text": "申请人："}, {"tag": "text", "text": "李四"}],
                                                   [{"tag": "a", "text": "查看", "href": "https://x"}]]}
    text, _ = parse_content(json.dumps(card), "interactive")
    assert text.splitlines() == ["工单 #4521 待审批", "申请人：", "李四"]


def test_parse_interactive_without_text_has_placeholder():
    assert parse_content(json.dumps({"elements": []}), "interactive")[0] == "[卡片消息]"


def test_parse_merge_forward_is_a_placeholder_for_the_relay():
    from lark_bridge.lark_client import MERGE_FORWARD_PLACEHOLDER
    assert parse_content(json.dumps({"content": "Merged and Forwarded Message"}), "merge_forward") == (
        MERGE_FORWARD_PLACEHOLDER, [])


def test_attachments_remember_their_message_id():
    _, atts = parse_content(json.dumps({"image_key": "k"}), "image", "om_sub")
    assert atts[0].message_id == "om_sub"


def _client_with(get_response):
    from types import SimpleNamespace
    from lark_bridge.lark_client import LarkClient
    c = LarkClient.__new__(LarkClient)
    c.name = "ops"
    c._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(get=lambda req: get_response))))
    return c


def _item(mid, t, msg_type="text", text="x", name="张三"):
    from types import SimpleNamespace
    return SimpleNamespace(message_id=mid, msg_type=msg_type, create_time=str(t),
                           body=SimpleNamespace(content=json.dumps({"text": text})),
                           sender=SimpleNamespace(sender_name=name, id="ou_1"))


async def test_fetch_merge_forward_drops_parent_and_sorts_by_time():
    from types import SimpleNamespace
    resp = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[
        _item("om_parent", 5, msg_type="merge_forward"), _item("om_b", 3, text="second"), _item("om_a", 1, text="first"),
    ]))
    subs = await _client_with(resp).fetch_merge_forward("om_parent")
    assert [(s.message_id, s.sender) for s in subs] == [("om_a", "张三"), ("om_b", "张三")]


async def test_quoted_message_reuses_parser_for_new_types():
    from types import SimpleNamespace
    resp = SimpleNamespace(success=lambda: True, data=SimpleNamespace(items=[SimpleNamespace(
        msg_type="share_chat", body=SimpleNamespace(content=json.dumps({"chat_id": "oc_q"})))]))
    assert await _client_with(resp).fetch_quoted("om_q") == "[分享群聊 chat_id=oc_q]"


@pytest.mark.parametrize("msg_type,content,check", [
    ("merge_forward", {"content": "Merged and Forwarded Message"}, lambda m: m.merge_forward and not m.shared_chat_ids),
    ("share_chat", {"chat_id": "oc_7"}, lambda m: m.shared_chat_ids == ["oc_7"] and not m.merge_forward),
    ("interactive", {"title": "告警", "elements": []}, lambda m: m.text == "告警"),
])
async def test_on_event_only_parses_and_never_calls_the_api(msg_type, content, check):
    import asyncio
    import time
    from types import SimpleNamespace
    from lark_bridge.lark_client import LarkClient

    c = LarkClient.__new__(LarkClient)
    c.name, c.bot_open_id, c._client = "ops", "ou_bot", None  # any API call would blow up
    got = []

    async def handler(m):
        got.append(m)

    c._handler, c._loop = handler, asyncio.get_running_loop()
    message = SimpleNamespace(
        message_id="om_1", root_id=None, parent_id=None, thread_id=None, chat_id="oc_g", chat_type="p2p",
        message_type=msg_type, content=json.dumps(content), mentions=[], create_time=str(int(time.time() * 1000)))
    c._on_event(SimpleNamespace(event=SimpleNamespace(
        message=message, sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_me")))))
    await asyncio.sleep(0.01)
    assert len(got) == 1 and check(got[0])
