from datetime import datetime
from types import SimpleNamespace

import pytest

from clipbot.clipper.captions import ass_time, build_ass, group_words, realign, words_in_range
from clipbot.clipper.layout import (LayoutError, caption_y, check_layout_allowed, default_layout, filter_graph,
                                    validate_box)
from clipbot.db import DB
from clipbot.obsidian.writer import render_clip_log

BOX = {"x": 0.0, "y": 0.0, "w": 0.27, "h": 0.27}


# ---------------------------------------------------------------- layouts & compliance rule
def test_default_is_centered_but_sports_reactions_stay_face_only():
    assert default_layout("Just Chatting", sports_reaction=False) == "centered"
    assert default_layout("Fortnite", sports_reaction=False) == "centered"
    assert default_layout("NBA 2K26", sports_reaction=True) == "facecam"           # watch party: never the broadcast
    assert default_layout("Sports", sports_reaction=False) == "facecam"
    assert default_layout("Fortnite", False, preferred="stacked") == "stacked"
    assert default_layout("Just Chatting", False, preferred="stacked") == "centered"


def test_layout_rules():
    with pytest.raises(LayoutError):
        check_layout_allowed("centered", "Just Chatting", sports_reaction=True)     # broadcast risk
    with pytest.raises(LayoutError):
        check_layout_allowed("stacked", "Just Chatting", sports_reaction=False)     # no gameplay below
    check_layout_allowed("centered", "Just Chatting", sports_reaction=False)
    check_layout_allowed("facecam", "Just Chatting", sports_reaction=True)
    check_layout_allowed("stacked", "Madden NFL 26", sports_reaction=False)
    with pytest.raises(LayoutError):
        check_layout_allowed("sideways", "Fortnite", False)


def test_centered_graph_needs_no_box_and_places_text_in_the_bands():
    from clipbot.clipper.layout import hook_y
    g = filter_graph("centered", None)
    assert "gblur" in g and "overlay=x=(W-w)/2:y=(H-h)/2" in g and g.endswith("[v]")
    assert "crop=1080:ih" in filter_graph("centered", None, zoom=1.2)
    # 1080x608 video centered -> bands of 656px above and below
    assert hook_y("centered") == 656 - 140 and caption_y("centered") == 656 + 608 + 150
    assert hook_y("facecam") is None


def test_box_validation():
    with pytest.raises(LayoutError):
        validate_box(None)
    with pytest.raises(LayoutError):
        validate_box({"x": 0.5, "y": 0.5, "w": 0.01, "h": 0.2})              # too thin
    b = validate_box({"x": 0.9, "y": 0.9, "w": 0.5, "h": 0.5})
    assert b["w"] == pytest.approx(0.1) and b["h"] == pytest.approx(0.1)       # clamped to the frame


def test_filter_graphs_are_well_formed():
    for layout in ("stacked", "facecam"):
        g = filter_graph(layout, BOX)
        assert g.startswith("[0:v]") and g.endswith("[v]") and "ass=subs.ass" in g
        assert g.count("[") == g.count("]")
    assert "vstack" in filter_graph("stacked", BOX)
    assert "gblur" in filter_graph("facecam", BOX)
    assert caption_y("stacked") == 760
    assert "Hook,,0,0,0,,{\\an5\\pos(540,516)" in build_ass([], 5, 1414, hook="Hi", hook_y=516)


# ---------------------------------------------------------------- captions
WORDS = [{"start": 0.0, "end": 0.4, "word": "No"}, {"start": 0.45, "end": 0.8, "word": "way"},
         {"start": 0.85, "end": 1.2, "word": "he"}, {"start": 1.25, "end": 1.6, "word": "hit"},
         {"start": 1.65, "end": 2.0, "word": "that!"}, {"start": 3.5, "end": 3.9, "word": "Bro"}]


def test_words_in_range_converts_to_clip_time():
    # transcript segment started at VOD 100s; clip is VOD 100.5s - 102s
    out = words_in_range(WORDS, segment_start=100, start=100.5, end=102)
    # "that!" starts inside the clip and runs past its end: shown, but cut off at the clip end
    assert [w["word"] for w in out] == ["way", "he", "hit", "that!"]
    assert out[0]["start"] == pytest.approx(0.0) and out[-1]["end"] == pytest.approx(1.5)
    assert all(w["word"] != "Bro" for w in out)          # starts after the clip: excluded


def test_grouping_breaks_on_size_punctuation_and_gaps():
    groups = group_words(WORDS)
    assert [[w["word"] for w in g] for g in groups] == [["No", "way", "he"], ["hit", "that!"], ["Bro"]]


def test_realign_keeps_timing_or_spreads_new_words():
    same = realign(WORDS[:3], "Nah way he")
    assert [w["word"] for w in same] == ["Nah", "way", "he"] and same[0]["start"] == 0.0
    spread = realign(WORDS[:3], "NO SHOT")
    assert [w["word"] for w in spread] == ["NO", "SHOT"]
    assert spread[0]["start"] == pytest.approx(0.0) and spread[-1]["end"] == pytest.approx(1.2)
    assert realign(WORDS, "") == []


def test_ass_file_has_hook_highlight_and_escapes():
    ass = build_ass(WORDS + [{"start": 4, "end": 4.5, "word": "{\\evil}"}], duration=6, caption_y=760,
                    hook="He did NOT see {that}", hook_seconds=4)
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    assert "Style: Hook" in ass and "Dialogue: 1,0:00:00.00,0:00:04.00,Hook" in ass
    assert "He did NOT see (that)" in ass                      # braces can't inject ASS tags
    assert "\\c&H003DC8FF}NO" in ass                            # spoken word highlighted gold, uppercase
    assert "(EVIL)" in ass and "\\evil" not in ass
    assert ass_time(65.5) == "0:01:05.50"


def test_ass_without_hook():
    assert "Hook,," not in build_ass(WORDS, 3, 760, hook=None)


# ---------------------------------------------------------------- clip log note
def test_clip_log_note():
    md = render_clip_log([
        {"id": 2, "user_name": "Lacy", "moment_title": "FNCS rant", "start_sec": 10, "end_sec": 35, "layout": "facecam",
         "hook": "Lacy can't believe it", "status": "done", "auto": 1, "output_path": r"C:\clips\a b.mp4",
         "created_at": "2026-12-02T21:00:00+00:00"},
        {"id": 1, "user_name": "Kai", "moment_title": "x", "start_sec": 0, "end_sec": 20, "layout": "stacked",
         "status": "failed", "error": "ffmpeg failed: boom", "created_at": "2026-12-02T20:00:00+00:00"},
    ], datetime(2026, 12, 2, 16, 0))
    assert "✅ ready (draft)" in md and "25s" in md
    assert "file:///C:/clips/a%20b.mp4" in md
    assert "❌ failed: ffmpeg failed: boom" in md
    assert "No clips yet" in render_clip_log([], datetime(2026, 12, 2))


# ---------------------------------------------------------------- dashboard API
@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from clipbot.dashboard.app import create_app
    db = DB(":memory:")
    db.upsert_campaign({"id": "c1", "source": "t", "name": "Lacy Clipping", "brand": "Reach", "category": "Streamer",
                        "type": "cpm", "rate_per_1k": 1, "budget_total": 100, "budget_remaining": 100,
                        "platforms": "[]", "requires_application": 0, "description": "", "url": "", "status": "active",
                        "matched": 1, "match_reason": "", "linked_streamers": '["lacy"]', "score": 50})
    mid = db.insert_moment({"user_login": "lacy", "user_name": "Lacy", "video_id": "99", "category": "Just Chatting",
                            "sports_reaction": 1, "signal_ts": "2026-12-02T20:00:00+00:00", "segment_start": 100,
                            "segment_end": 160, "best_start": 110, "best_end": 140, "gate_allowed": 1,
                            "words_json": '[{"start": 12, "end": 12.4, "word": "hello"}]', "hooks": ["h1"],
                            "status": "scored", "final_score": 85})
    blocked = db.insert_moment({"user_login": "kaicenat", "user_name": "Kai", "video_id": "98", "status": "blocked",
                                "signal_ts": "2026-12-02T20:00:00+00:00"})
    cfg = SimpleNamespace(raw={"compliance": {"allowed_streamers": []}})
    eng = SimpleNamespace(db=db, cfg=cfg, status={}, moments=None)
    return TestClient(create_app(eng)), db, mid, blocked


def test_editor_payload_and_rules(client):
    c, db, mid, _ = client
    e = c.get(f"/api/moments/{mid}/editor").json()
    assert e["allowed"] and e["layout"] == "facecam" and not e["stacked_allowed"]
    assert e["start"] == 110 and e["end"] == 140 and e["captions"] == "hello"
    assert e["facecam"] is None


def test_clip_requires_facecam_then_queues(client):
    c, db, mid, _ = client
    r = c.post("/api/clips", json={"moment_id": mid, "start": 110, "end": 140, "hook": "h1"})
    assert r.status_code == 400 and "facecam" in r.json()["detail"]
    assert c.post("/api/facecam/lacy", json={"x": 0, "y": 0, "w": 0.3, "h": 0.3}).status_code == 200
    r = c.post("/api/clips", json={"moment_id": mid, "start": 110, "end": 140, "layout": "stacked"})
    assert r.status_code == 400                                            # watch party: no stacked
    r = c.post("/api/clips", json={"moment_id": mid, "start": 110, "end": 140, "hook": "h1"})
    assert r.status_code == 200
    clips = c.get("/api/clips").json()
    assert clips[0]["status"] == "queued" and clips[0]["layout"] == "facecam" and clips[0]["length"] == 30


def test_compliance_gate_blocks_clipping_and_frames(client):
    c, db, _, blocked = client
    db.kv_set("facecam:kaicenat", {"x": 0, "y": 0, "w": 0.3, "h": 0.3})
    assert c.post("/api/clips", json={"moment_id": blocked, "start": 0, "end": 20}).status_code == 403
    assert c.get(f"/api/moments/{blocked}/frame").status_code == 403


def test_bad_lengths_rejected(client):
    c, db, mid, _ = client
    db.kv_set("facecam:lacy", {"x": 0, "y": 0, "w": 0.3, "h": 0.3})
    assert c.post("/api/clips", json={"moment_id": mid, "start": 110, "end": 111}).status_code == 400
    assert c.post("/api/clips", json={"moment_id": mid, "start": 0, "end": 500}).status_code == 400
