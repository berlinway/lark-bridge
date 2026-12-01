import asyncio
import json

import pytest

from lark_bridge.config import BotBinding, Config
from lark_bridge.lark_client import Incoming
from lark_bridge.orca import OrcaError
from lark_bridge.relay import Relay
from lark_bridge.store import Store

ME = "ou_me"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s
        await asyncio.sleep(0)


class FakeLark:
    def __init__(self):
        self.cards = {}  # card_id -> list of card json
        self.reactions = []
        self.downloads = []  # (message_id used, resource key)
        self.n = 0

    async def reply_card(self, message_id, card):
        self.n += 1
        cid = f"card{self.n}"
        self.cards[cid] = [card]
        return cid

    async def update_card(self, cid, card):
        self.cards[cid].append(card)

    async def react(self, mid, emoji):
        self.reactions.append((mid, emoji))

    fail_download = False

    async def fetch_quoted(self, mid):
        return f"quoted text of {mid}"

    async def download(self, mid, att, dest):
        if self.fail_download:
            raise RuntimeError("99991672 no im:resource permission")
        self.downloads.append((mid, att.key))
        return dest / att.name

    chats = {}  # chat_id -> (name, description); missing = no permission
    merged = None  # list[SubMessage] or an Exception to raise

    async def chat_info(self, chat_id):
        return self.chats.get(chat_id)

    async def fetch_merge_forward(self, mid):
        if isinstance(self.merged, Exception):
            raise self.merged
        return self.merged or []

    def last(self, cid):
        return json.loads(self.cards[cid][-1])


class FakeOrca:
    """Each send makes the bot answer `answer` after `delay_polls` state polls."""

    def __init__(self, answer="hi", delay_polls=2, fail_followup=False, fail_all=False):
        self.answer, self.delay, self.fail_followup, self.fail_all = answer, delay_polls, fail_followup, fail_all
        self.entries = {}
        self.pending = {}  # chat -> polls left
        self.sends = []
        self.n = 0

    async def send(self, bot, chat, subject, body):
        if self.fail_all:
            raise OrcaError("runtime_unreachable", "Orca is not running")
        if chat != "new" and self.fail_followup:
            raise OrcaError("chat_closed", "closed")
        self.sends.append((bot, chat, subject, body))
        if chat == "new":
            self.n += 1
            chat = f"chat{self.n}"
            self.entries[chat] = []
        self.entries[chat].append({"kind": "message", "role": "user", "text": f"Subject: {subject}\n{body}"})
        self.pending[chat] = self.delay
        self.last_new = chat

    find_delay = 0  # event-loop yields before the new chat "shows up"

    async def find_new_chat(self, bot, token):
        for _ in range(self.find_delay):
            await asyncio.sleep(0)
        for chat, es in self.entries.items():
            if any(token in e["text"] for e in es):
                return chat
        raise OrcaError("chat_not_found", token)

    async def session_state(self, chat):
        left = self.pending.get(chat, 0)
        if left > 0:
            self.pending[chat] = left - 1
            if left == 1:
                self.entries[chat].append({"kind": "message", "role": "assistant", "text": self.answer})
                return "done"
            return "working"
        return "done"

    async def read_entries(self, chat):
        return list(self.entries[chat])


def binding(name, orca_bot=None, **kw):
    return BotBinding(name=name, orca_bot=orca_bot or name, lark_app_id=f"cli_{name}", lark_app_secret="s", **kw)


def make_multi(tmp_path, bindings, orca=None, **cfg_kw):
    cfg = Config(bots=bindings, allowed_users=[ME], **cfg_kw)
    clock = Clock()
    larks = {b.name: FakeLark() for b in bindings}
    orca = orca or FakeOrca()
    relay = Relay(cfg, larks, orca, Store(str(tmp_path / "t.db")), clock=clock, sleep=clock.sleep)
    return relay, larks, orca, clock


def make(tmp_path, orca=None, **cfg_kw):
    relay, larks, orca, clock = make_multi(tmp_path, [binding("ops")], orca, **cfg_kw)
    return relay, larks["ops"], orca, clock


def msg(mid, thread=None, sender=ME, text="你好", via="ops", chat="oc_1", group=False, mentioned=True, **kw):
    return Incoming(binding=via, thread_key=thread or mid, chat_id=chat, chat_type="group" if group else "p2p",
                    message_id=mid, sender_open_id=sender, text=text, mentioned=mentioned, **kw)


async def test_new_thread_opens_new_chat_and_posts_answer(tmp_path):
    relay, lark, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1"))
    assert orca.sends[0][1] == "new"
    assert "[lb:ops:om_1]" in orca.sends[0][2]
    card = lark.last("card1")
    assert "完成" in card["header"]["title"]["content"]
    assert card["elements"][0]["content"] == "hi"
    assert ("om_1", "DONE") in lark.reactions


async def test_followup_in_same_thread_reuses_chat(tmp_path):
    relay, lark, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1"))
    await relay.handle(msg("om_2", thread="om_1", text="继续"))
    assert [s[1] for s in orca.sends] == ["new", "chat1"]
    assert lark.last("card2")["elements"][0]["content"] == "hi"


async def test_different_threads_get_different_chats(tmp_path):
    relay, _, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1"))
    await relay.handle(msg("om_9"))
    assert [s[1] for s in orca.sends] == ["new", "new"]


async def test_idle_thread_expires_to_new_chat(tmp_path):
    relay, _, orca, clock = make(tmp_path, idle_expire_hours=1)
    await relay.handle(msg("om_1"))
    clock.t += 2 * 3600
    await relay.handle(msg("om_2", thread="om_1"))
    assert [s[1] for s in orca.sends] == ["new", "new"]


async def test_closed_chat_falls_back_to_new_chat(tmp_path):
    relay, _, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1"))
    orca.fail_followup = True
    await relay.handle(msg("om_2", thread="om_1"))
    assert [s[1] for s in orca.sends] == ["new", "new"]


async def test_unknown_user_is_denied_and_told_open_id(tmp_path):
    relay, lark, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1", sender="ou_stranger"))
    assert orca.sends == []
    assert "ou_stranger" in lark.last("card1")["elements"][0]["content"]


async def test_orca_down_shows_error_card(tmp_path):
    relay, lark, _, _ = make(tmp_path, orca=FakeOrca(fail_all=True))
    await relay.handle(msg("om_1"))
    card = lark.last("card1")
    assert "出错" in card["header"]["title"]["content"]
    assert "Orca is not running" in card["elements"][0]["content"]


async def test_timeout_leaves_session_and_marks_card(tmp_path):
    relay, lark, _, _ = make(tmp_path, orca=FakeOrca(delay_polls=10_000), turn_timeout=60)
    await relay.handle(msg("om_1"))
    assert "超时" in lark.last("card1")["header"]["title"]["content"]


async def test_concurrency_cap_queues_extra_turns(tmp_path):
    orca = FakeOrca(delay_polls=3)
    relay, lark, orca, _ = make(tmp_path, orca=orca, max_concurrent=1)
    running = 0
    peak = 0
    real_send = orca.send

    async def send(*a):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await real_send(*a)

    orca.send = send
    orig_run = relay._run_turn

    async def run_turn(*a):
        nonlocal running
        try:
            await orig_run(*a)
        finally:
            running -= 1

    relay._run_turn = run_turn
    await asyncio.gather(relay.handle(msg("om_1")), relay.handle(msg("om_2")), relay.handle(msg("om_3")))
    assert peak == 1
    assert len(orca.sends) == 3
    queued_texts = [json.loads(cs[0])["elements"][0]["content"] for cs in lark.cards.values()]
    assert any("排队" in t for t in queued_texts)


async def test_each_lark_bot_routes_to_its_own_orca_bot(tmp_path):
    relay, larks, orca, _ = make_multi(tmp_path, [binding("ops"), binding("coder")])
    await relay.handle(msg("om_1", via="ops"))
    await relay.handle(msg("om_2", via="coder"))
    assert [s[0] for s in orca.sends] == ["ops", "coder"]
    assert "ops" in larks["ops"].last("card1")["header"]["title"]["content"]
    assert "coder" in larks["coder"].last("card1")["header"]["title"]["content"]


async def test_same_thread_seen_by_two_lark_bots_gets_two_chats(tmp_path):
    relay, _, orca, _ = make_multi(tmp_path, [binding("ops"), binding("coder")])
    await relay.handle(msg("om_1", via="ops"))
    await relay.handle(msg("om_1", via="coder"))
    await relay.handle(msg("om_2", thread="om_1", via="coder"))
    assert [(s[0], s[1]) for s in orca.sends] == [("ops", "new"), ("coder", "new"), ("coder", "chat2")]


async def test_chat_override_within_one_lark_bot(tmp_path):
    relay, _, orca, _ = make_multi(tmp_path, [binding("ops", chats={"oc_dev": "coder"})])
    await relay.handle(msg("om_1", chat="oc_dev"))
    await relay.handle(msg("om_2", chat="oc_other"))
    assert [s[0] for s in orca.sends] == ["coder", "ops"]


async def test_per_bot_allowlist_overrides_global(tmp_path):
    relay, larks, orca, _ = make_multi(tmp_path, [binding("ops"), binding("open", allowed_users=["ou_guest"])])
    await relay.handle(msg("om_1", via="open", sender="ou_guest"))
    await relay.handle(msg("om_2", via="open", sender=ME))
    await relay.handle(msg("om_3", via="ops", sender="ou_guest"))
    assert [s[0] for s in orca.sends] == ["open"]


async def test_concurrency_cap_is_global_across_bots(tmp_path):
    relay, _, orca, _ = make_multi(tmp_path, [binding("ops"), binding("coder")],
                                   orca=FakeOrca(delay_polls=3), max_concurrent=1)
    running = peak = 0
    orig = relay._run_turn

    async def run_turn(*a):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await orig(*a)
        finally:
            running -= 1

    relay._run_turn = run_turn
    await asyncio.gather(relay.handle(msg("om_1", via="ops")), relay.handle(msg("om_2", via="coder")))
    assert peak == 1 and len(orca.sends) == 2


async def test_redelivered_event_runs_once(tmp_path):
    relay, _, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1"))
    await relay.handle(msg("om_1"))
    assert len(orca.sends) == 1


async def test_group_message_without_mention_outside_bot_thread_is_ignored(tmp_path):
    relay, lark, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1", group=True, mentioned=False))
    assert orca.sends == [] and lark.cards == {}


async def test_group_followup_in_bot_thread_needs_no_mention(tmp_path):
    relay, _, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1", group=True))
    await relay.handle(msg("om_2", thread="om_1", group=True, mentioned=False, text="继续"))
    assert [s[1] for s in orca.sends] == ["new", "chat1"]


async def test_stranger_chatting_in_bot_thread_is_silently_ignored(tmp_path):
    relay, lark, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1", group=True))
    await relay.handle(msg("om_2", thread="om_1", group=True, mentioned=False, sender="ou_x"))
    assert len(orca.sends) == 1 and len(lark.cards) == 1


async def test_attachments_are_downloaded_and_listed_for_the_bot(tmp_path):
    from lark_bridge.lark_client import Attachment
    relay, _, orca, _ = make(tmp_path, media_dir=str(tmp_path / "media"))
    atts = [Attachment("image", "img_k", "image.png"), Attachment("file", "f_k", "app.log")]
    await relay.handle(msg("om_1", text="看下这个报错", attachments=atts))
    body = orca.sends[0][3]
    assert str(tmp_path / "media" / "ops" / "om_1" / "image.png") in body
    assert "app.log" in body and "看下这个报错" in body


async def test_image_only_message_with_failed_download_shows_error(tmp_path):
    from lark_bridge.lark_client import Attachment
    relay, lark, orca, _ = make(tmp_path)
    lark.fail_download = True
    await relay.handle(msg("om_1", text="", attachments=[Attachment("image", "k", "image.png")]))
    assert orca.sends == []
    card = lark.last("card1")
    assert "出错" in card["header"]["title"]["content"] and "im:resource" in card["elements"][0]["content"]


async def test_quoted_message_is_fetched_and_passed(tmp_path):
    relay, _, orca, _ = make(tmp_path)
    await relay.handle(msg("om_2", quote_parent_id="om_0"))
    assert "> quoted text of om_0" in orca.sends[0][3]


async def test_threads_never_expire_by_default(tmp_path):
    relay, _, orca, clock = make(tmp_path)
    await relay.handle(msg("om_1"))
    clock.t += 365 * 86400
    await relay.handle(msg("om_2", thread="om_1"))
    assert [s[1] for s in orca.sends] == ["new", "chat1"]


async def test_unmentioned_followup_while_first_chat_is_opening_is_not_dropped(tmp_path):
    orca = FakeOrca()
    orca.find_delay = 20
    relay, _, orca, _ = make(tmp_path, orca=orca)
    first = asyncio.create_task(relay.handle(msg("om_1", group=True)))
    await asyncio.sleep(0)  # first turn is now opening its chat, nothing in the store yet
    await relay.handle(msg("om_2", thread="om_1", group=True, mentioned=False, text="补充一句"))
    await first
    assert [s[1] for s in orca.sends] == ["new", "chat1"]


async def test_group_chatter_is_not_written_to_sqlite(tmp_path):
    relay, _, _, _ = make(tmp_path)
    await relay.handle(msg("om_1", group=True, mentioned=False))
    count = relay.store._db.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
    assert count == 0


# ---- forwarded content: merge_forward, share_chat ----

def _sub(mid, msg_type, content, t, sender="ou_a"):
    from lark_bridge.lark_client import SubMessage
    return SubMessage(message_id=mid, msg_type=msg_type, content=json.dumps(content), create_time=t, sender=sender)


async def test_merge_forward_is_expanded_in_order_with_sub_message_attachments(tmp_path):
    from lark_bridge.lark_client import MERGE_FORWARD_PLACEHOLDER
    relay, lark, orca, _ = make(tmp_path, users={"ou_a": "张三"})
    lark.merged = [
        _sub("om_s1", "text", {"text": "线上 502 了"}, 1_700_000_000_000),
        _sub("om_s2", "image", {"image_key": "img_1"}, 1_700_000_060_000, sender="ou_b"),
        _sub("om_s3", "post", {"zh_cn": {"content": [[{"tag": "text", "text": "已回滚"}]]}}, 1_700_000_120_000),
    ]
    await relay.handle(msg("om_1", text=MERGE_FORWARD_PLACEHOLDER, merge_forward=True))
    body = orca.sends[0][3]
    assert "（共 3 条）" in body
    assert body.index("线上 502 了") < body.index("[图片]") < body.index("已回滚")
    assert "张三：线上 502 了" in body and "ou_b：[图片]" in body
    # The sub-message's image is downloaded with the sub-message's own id, not the parent's.
    assert lark.downloads == [("om_s2", "img_1")]
    assert "image.png" in body


async def test_merge_forward_expand_failure_still_delivers(tmp_path):
    from lark_bridge.lark_client import MERGE_FORWARD_PLACEHOLDER
    relay, lark, orca, _ = make(tmp_path)
    lark.merged = RuntimeError("230002 bot not in chat")
    await relay.handle(msg("om_1", text=MERGE_FORWARD_PLACEHOLDER, merge_forward=True))
    assert "展开失败" in orca.sends[0][3] and "230002" in orca.sends[0][3]


async def test_share_chat_is_enriched_with_group_name_and_description(tmp_path):
    from lark_bridge.lark_client import share_chat_text
    relay, lark, orca, _ = make(tmp_path)
    lark.chats = {"oc_x": ("支付告警群", "支付链路 oncall")}
    await relay.handle(msg("om_1", text=share_chat_text("oc_x"), shared_chat_ids=["oc_x"]))
    assert "[分享群聊 chat_id=oc_x 群名称=支付告警群 群描述=支付链路 oncall]" in orca.sends[0][3]


async def test_share_chat_without_permission_keeps_chat_id_only(tmp_path):
    from lark_bridge.lark_client import share_chat_text
    relay, _, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1", text=share_chat_text("oc_secret"), shared_chat_ids=["oc_secret"]))
    assert "[分享群聊 chat_id=oc_secret]" in orca.sends[0][3]
