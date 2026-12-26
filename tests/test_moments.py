from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from clipbot.db import DB, iso
from clipbot.moments.chat import SpikeDetector
from clipbot.moments.media import SR, loudness_spike
from clipbot.moments.pipeline import parse_twitch_duration, vod_link
from clipbot.moments.scorer import ClaudeScorer, build_prompt
from clipbot.obsidian.writer import render_clip_queue
from clipbot.scoring import moment_signal_score


# ---------------------------------------------------------------- signal score
def test_signal_score_zero_without_signals():
    assert moment_signal_score(None, None, None) == 0


def test_signal_score_monotonic_and_bounded():
    assert moment_signal_score(4, None, None) > moment_signal_score(2, None, None)
    assert moment_signal_score(None, 500, None) > moment_signal_score(None, 20, None)
    both = moment_signal_score(4, 200, None)
    assert both > moment_signal_score(4, None, None) and both > moment_signal_score(None, 200, None)
    assert moment_signal_score(50, 1_000_000, 40, sports=True) == 100


def test_signal_score_sports_boost():
    assert moment_signal_score(3, None, None, sports=True) > moment_signal_score(3, None, None)


# ---------------------------------------------------------------- chat spikes
def feed(det, start, seconds, per_second):
    t = start
    while t < start + seconds:
        for _ in range(per_second):
            det.add(t, "W W W")
        t += 1
    return t


def test_spike_detected_after_warmup():
    det = SpikeDetector(window=15, baseline_minutes=5, multiplier=3, min_messages=25, cooldown=90, warmup=120)
    t = feed(det, 0, 300, 1)                       # calm: ~15 msgs per 15s
    assert det.check(t) is None
    t = feed(det, t, 15, 6)                        # burst: 90 msgs in 15s
    spike = det.check(t, "kaicenat")
    assert spike and spike.channel == "kaicenat" and spike.count >= 80
    assert spike.ratio > 4 and "w" in spike.top_words


def test_no_spike_during_warmup_or_cooldown():
    det = SpikeDetector(warmup=120, cooldown=90)
    t = feed(det, 0, 30, 10)                       # huge rate, but still warming up
    assert det.check(t) is None
    t = feed(det, t, 300, 1)
    t = feed(det, t, 15, 8)
    assert det.check(t) is not None
    t = feed(det, t, 15, 8)
    assert det.check(t) is None                    # cooldown


def test_min_messages_blocks_tiny_channels():
    det = SpikeDetector(min_messages=25, warmup=60)
    for i in range(200):
        det.add(i * 2.0, "hi")                     # 1 msg every 2s
    t = 400
    for i in range(20):
        det.add(t + i * 0.5, "lol")                # 20 msgs in 10s: big ratio, below minimum
    assert det.check(t + 10) is None


# ---------------------------------------------------------------- media helpers
def test_loudness_spike_finds_the_yell():
    rng = np.random.default_rng(0)
    audio = (rng.standard_normal(SR * 20) * 0.02).astype(np.float32)
    audio[SR * 12: SR * 14] *= 10                  # +20 dB for 2 seconds
    db, peak = loudness_spike(audio)
    assert 15 < db < 25 and 11 <= peak <= 14


def test_loudness_spike_short_audio():
    assert loudness_spike(np.zeros(100, dtype=np.float32)) == (0.0, 0.0)


def test_parse_twitch_duration_and_vod_link():
    assert parse_twitch_duration("2h24m3s") == 8643
    assert parse_twitch_duration("45s") == 45
    assert vod_link("123", 3725) == "https://www.twitch.tv/videos/123?t=1h2m5s"
    assert vod_link(None, 10) == ""


# ---------------------------------------------------------------- db merge + budget
def test_moment_merge_window_and_clip_dedupe():
    db = DB(":memory:")
    t = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    mid = db.insert_moment({"user_login": "kaicenat", "signal_ts": iso(t), "sources": ["chat_spike"],
                            "clip_id": "abc", "status": "new"})
    assert db.moment_near("kaicenat", iso(t + timedelta(seconds=40)), 60)["id"] == mid
    assert db.moment_near("kaicenat", iso(t + timedelta(seconds=120)), 60) is None
    assert db.moment_near("jynxzi", iso(t), 60) is None
    assert db.clip_seen("abc") and not db.clip_seen("zzz")
    db.update_moment(mid, sources=["chat_spike", "clip"], hooks=["a", "b"])
    m = db.get_moment(mid)
    assert m["sources"] == ["chat_spike", "clip"] and m["hooks"] == ["a", "b"]


class _Usage:
    def __init__(self, i, o):
        self.input_tokens, self.output_tokens = i, o
        self.cache_creation_input_tokens = self.cache_read_input_tokens = 0


def test_cost_math_and_budget_stop():
    assert ClaudeScorer.cost("claude-haiku-5-5", _Usage(2000, 500)) == pytest.approx(0.00045)
    assert ClaudeScorer.cost("claude-opus-5-5", _Usage(2000, 1500)) == pytest.approx(0.038)
    db = DB(":memory:")
    s = ClaudeScorer(db, api_key="", daily_budget_usd=0.01)
    s._add_spend(0.02)
    s.client = object()                            # would crash if actually called
    assert s._call("claude-haiku-5-5", "x").error == "budget"


def test_build_prompt_includes_signals_and_transcript():
    p = build_prompt({"user_name": "KaiCenat", "stream_title": "NBA watch party", "category": "Just Chatting",
                      "chat_count": 120, "chat_baseline": 20, "chat_sample": "NO WAY | W",
                      "clip_id": "c", "clip_title": "kai loses it", "clip_views": 900,
                      "loudness_spike_db": 14.2, "segment_start": 100, "segment_end": 160},
                     "[ 1.0s] no way he hit that", "Kai Campaign")
    for s in ("KaiCenat", "NBA watch party", "120 messages", "kai loses it", "+14.2 dB", "60s of audio",
              "no way he hit that", "Kai Campaign"):
        assert s in p


# ---------------------------------------------------------------- Clip Queue note
NOW = datetime(2026, 12, 2, 15, 0)


def test_clip_queue_sorting_labels_and_hidden():
    rows = [
        {"id": 1, "user_name": "Kai", "title": "Game winner reaction", "final_score": 91, "status": "scored",
         "sports_reaction": 1, "hooks": ["He did NOT see that coming"], "why": "Huge payoff.",
         "video_id": "9", "best_start": 65, "best_end": 95, "signal_ts": "2026-12-02T20:00:00+00:00"},
        {"id": 2, "user_name": "Bob", "clip_title": "random", "signal_score": 40, "status": "blocked",
         "signal_ts": "2026-12-02T20:01:00+00:00"},
        {"id": 3, "user_name": "Gone", "signal_score": 99, "status": "dismissed", "signal_ts": "2026-12-02T20:02:00+00:00"},
    ]
    md = render_clip_queue(rows, NOW)
    assert md.index("Game winner reaction") < md.index("random")
    assert "Gone" not in md
    assert "🔒 no campaign/permission" in md and "🏀" in md
    assert "He did NOT see that coming" in md
    assert "videos/9?t=0h1m5s" in md
    assert "Suggested cut:** 30s" in md


def test_clip_queue_empty():
    assert "No moments yet" in render_clip_queue([], NOW)


def test_no_false_spike_right_after_joining_a_busy_chat():
    """Regression: joining a chat that is steadily busy must not look like a spike after warm-up
    (the minutes before we joined used to count as silence)."""
    det = SpikeDetector(window=15, baseline_minutes=5, multiplier=3, min_messages=25, warmup=120)
    t = 1000
    while t < 1000 + 400:                 # steady 4 msgs/s from the moment we join, checked every 5s
        for _ in range(4):
            det.add(t, "lol")
        t += 1
        if t % 5 == 0:
            assert det.check(t) is None, f"false spike at +{t - 1000}s"
    t = feed(det, t, 15, 20)              # then a real burst: 20 msgs/s
    assert det.check(t) is not None


def test_total_spend_includes_prior_and_all_days():
    db = DB(":memory:")
    s = ClaudeScorer(db, api_key="", credit_usd=5.0, credit_used_before_usd=0.0124)
    db.kv_set("claude_spend:2026-12-01", 0.01)
    s._add_spend(0.005)                                   # today
    assert s.spent_total() == pytest.approx(0.0274)
    assert s.credit == 5.0
