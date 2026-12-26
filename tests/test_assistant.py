"""The dashboard chat assistant: its tools, the pause switch, and the tool-use loop (with a fake Claude)."""
import json
from types import SimpleNamespace

import pytest

from clipbot.assistant import TOOLS, Assistant
from clipbot.db import DB


class FakeSched:
    running = True

    def __init__(self):
        self.calls = []

    def pause(self):
        self.calls.append("pause")

    def resume(self):
        self.calls.append("resume")


def make_engine():
    from clipbot.engine import Engine
    db = DB(":memory:")
    eng = Engine.__new__(Engine)                      # skip network setup; only what the assistant uses
    eng.db, eng.status = db, {"streams": "OK 10:00"}
    eng.cfg = SimpleNamespace(raw={}, watchlist=["jynxzi"], secret=lambda name: "")
    eng.moments = SimpleNamespace(paused=False, scorer=SimpleNamespace(
        spent_today=lambda: 0.01, daily_budget=0.5, spent_total=lambda: 0.3, credit=5.0))
    eng.renderer = SimpleNamespace(hold=False)
    eng.sched = FakeSched()
    eng.pause_listeners = []
    mid = db.insert_moment({"user_login": "jynxzi", "user_name": "Jynxzi", "status": "scored",
                            "signal_ts": "2026-12-20T20:00:00+00:00", "title": "Jynxzi rage", "final_score": 62})
    db.update_moment(mid, final_score=62, why="Huge reaction")
    cid = db.insert_clip({"moment_id": mid, "user_login": "jynxzi", "start_sec": 0, "end_sec": 30,
                          "layout": "centered", "hook": "Jynxzi loses it", "status": "failed", "error": "VOD deleted"})
    return eng, db, cid


def test_tool_schemas_are_valid():
    names = [t["name"] for t in TOOLS]
    assert len(names) == len(set(names))
    for t in TOOLS:
        assert t["input_schema"]["type"] == "object" and t["input_schema"]["additionalProperties"] is False
        assert hasattr(Assistant, "t_" + t["name"]), t["name"]
    assert not any("post" in n and "retry" not in n and "list" not in n for n in names)   # it can never publish


def test_pause_and_resume_flip_everything():
    eng, _db, _ = make_engine()
    heard = []
    eng.pause_listeners.append(heard.append)
    bot = Assistant(eng)
    assert "Paused" in bot.t_pause_clipbot()
    assert eng.paused and eng.moments.paused and eng.renderer.hold and eng.sched.calls == ["pause"]
    assert "already paused" in bot.t_pause_clipbot()
    assert "Resumed" in bot.t_resume_clipbot()
    assert not eng.paused and not eng.renderer.hold and eng.sched.calls == ["pause", "resume"]
    assert heard == [True, False]


def test_read_tools_and_clip_actions():
    eng, db, cid = make_engine()
    bot = Assistant(eng)
    clips = json.loads(bot.t_list_clips(status="any", hours=10_000))["clips"]
    assert clips[0]["id"] == cid and clips[0]["score"] == 62
    d = json.loads(bot.t_clip_details(cid))
    assert d["moment"]["why"] == "Huge reaction" and d["clip"]["error"] == "VOD deleted"
    assert json.loads(bot.t_get_status())["state"] == "running"
    assert "Re-queued" in bot.t_retry_clip(cid) and db.get_clip(cid)["status"] == "queued"
    assert "only failed" in bot.t_retry_clip(cid)
    assert "Skipped" in bot.t_skip_clip(cid) and db.get_clip(cid)["status"] == "skipped"
    assert "No clip" in bot.t_clip_details(99999)


def _resp(content, stop):
    return SimpleNamespace(content=content, stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=1000, output_tokens=100,
                                                 cache_creation_input_tokens=0, cache_read_input_tokens=0))


def test_chat_loop_runs_tools_and_saves_history():
    eng, db, cid = make_engine()
    bot = Assistant(eng)
    calls = []

    def create(**kw):
        calls.append(kw)
        if len(calls) == 1:
            return _resp([SimpleNamespace(type="tool_use", id="t1", name="pause_clipbot", input={})], "tool_use")
        if len(calls) == 2:
            assert kw["messages"][-1]["content"][0]["type"] == "tool_result"
        return _resp([SimpleNamespace(type="text", text="Done, **ClipBot is paused**.")], "end_turn")

    bot.client = SimpleNamespace(messages=SimpleNamespace(create=create))
    out = bot.ask("pause it")
    assert out["reply"].startswith("Done") and out["actions"] and eng.paused
    assert calls[0]["model"] == "claude-haiku-5-5"
    h = bot.history()
    assert [x["role"] for x in h] == ["user", "assistant"] and h[1]["actions"]
    assert bot.spent_today() > 0
    # the next question carries the earlier exchange as plain-text context
    bot.ask("and now?")
    first_msgs = calls[-1]["messages"]
    assert first_msgs[0] == {"role": "user", "content": "pause it"} and first_msgs[1]["role"] == "assistant"


def test_budget_cap_blocks_chat():
    eng, db, _ = make_engine()
    bot = Assistant(eng)
    bot.client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: pytest.fail("should not call Claude")))
    db.kv_set(bot._spend_key(), 1.0)
    assert "budget" in bot.ask("hi")["reply"]
