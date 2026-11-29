import asyncio
import json

import pytest

from lark_bridge.config import Config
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

    async def find_new_chat(self, bot, token):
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


def make(tmp_path, orca=None, **cfg_kw):
    cfg = Config(lark_app_id="a", lark_app_secret="b", default_bot="ops", allowed_users=[ME], **cfg_kw)
    clock = Clock()
    lark = FakeLark()
    orca = orca or FakeOrca()
    relay = Relay(cfg, lark, orca, Store(str(tmp_path / "t.db")), clock=clock, sleep=clock.sleep)
    return relay, lark, orca, clock


def msg(mid, thread=None, sender=ME, text="你好"):
    return Incoming(thread_key=thread or mid, chat_id="oc_1", chat_type="p2p",
                    message_id=mid, sender_open_id=sender, text=text)


async def test_new_thread_opens_new_chat_and_posts_answer(tmp_path):
    relay, lark, orca, _ = make(tmp_path)
    await relay.handle(msg("om_1"))
    assert orca.sends[0][1] == "new"
    assert "[lb:om_1]" in orca.sends[0][2]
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
