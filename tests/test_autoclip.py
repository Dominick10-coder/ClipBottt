import pytest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from clipbot.clipper.facecam import face_to_box, pick_camera_face
from clipbot.db import DB, iso
from clipbot.reports import render_report, report_clips, stage_files


# ---------------------------------------------------------------- automatic facecam
def test_camera_face_is_the_one_that_stays_put():
    cam = {"cx": 0.15, "cy": 0.15, "w": 0.06, "h": 0.08, "score": 0.9}
    frames = [[cam, {"cx": 0.7, "cy": 0.6, "w": 0.1, "h": 0.12, "score": 0.95}],    # big face in gameplay, once
              [{**cam, "cx": 0.152}],
              [{**cam, "cy": 0.148}, {"cx": 0.3, "cy": 0.8, "w": 0.05, "h": 0.06, "score": 0.85}]]
    f = pick_camera_face(frames)
    assert abs(f["cx"] - 0.15) < 0.01 and f["hits"] == 3


def test_single_weak_sighting_is_rejected():
    frames = [[{"cx": 0.5, "cy": 0.5, "w": 0.05, "h": 0.06, "score": 0.85}], [], []]
    assert pick_camera_face(frames) is None


def test_face_to_box_snaps_to_corner_and_handles_full_cam():
    box = face_to_box({"cx": 0.146, "cy": 0.152, "w": 0.06, "h": 0.0815})          # Lacy's real cam ~ (0,0,.27,.27)
    assert box["x"] == 0.0 and box["y"] == 0.0 and 0.22 < box["w"] < 0.3
    full = face_to_box({"cx": 0.5, "cy": 0.4, "w": 0.2, "h": 0.35})                 # IRL / full-screen cam
    assert full["w"] > 0.8
    for b in (box, full):
        assert b["x"] >= 0 and b["y"] >= 0 and b["x"] + b["w"] <= 1.0001 and b["y"] + b["h"] <= 1.0001


# ---------------------------------------------------------------- daily report
def _setup(tmp_path):
    db = DB(":memory:")
    db.upsert_campaign({"id": "c1", "source": "t", "name": "Lacy Clipping", "brand": "Reach", "category": "Streamer",
                        "type": "cpm", "rate_per_1k": 1.5, "budget_total": 100, "budget_remaining": 100,
                        "platforms": "[]", "requires_application": 0, "description": "Use #lacyclips",
                        "url": "https://contentrewards.com/c/campaigns/c1", "status": "active", "matched": 1,
                        "match_reason": "", "linked_streamers": '["lacy"]', "score": 50})
    mid = db.insert_moment({"user_login": "lacy", "user_name": "Lacy", "title": "FNCS rant", "final_score": 88,
                            "status": "scored", "signal_ts": iso(), "why": "Huge payoff."})
    f = tmp_path / "src.mp4"
    f.write_bytes(b"video")
    cid = db.insert_clip({"moment_id": mid, "user_login": "lacy", "start_sec": 10, "end_sec": 38, "layout": "facecam",
                          "hook": "Lacy can't believe it", "status": "done", "output_path": str(f), "auto": 1})
    old = db.insert_clip({"moment_id": mid, "user_login": "lacy", "start_sec": 0, "end_sec": 20, "layout": "facecam",
                          "status": "done", "output_path": str(f)})
    db.execute("UPDATE clips SET created_at=? WHERE id=?", (iso(datetime.now(timezone.utc) - timedelta(days=3)), old))
    cfg = SimpleNamespace(raw={"compliance": {}, "poster": {"default_hashtags": ["clips"]}}, watchlist=[])
    return db, cfg, cid


def test_report_picks_new_clips_with_ready_captions(tmp_path):
    db, cfg, cid = _setup(tmp_path)
    since = iso(datetime.now(timezone.utc) - timedelta(hours=24))
    clips = report_clips(db, cfg, since, iso(datetime.now(timezone.utc) + timedelta(minutes=1)))
    assert [c["id"] for c in clips] == [cid]                                          # 3-day-old clip excluded
    c = clips[0]
    assert c["campaign"]["name"] == "Lacy Clipping" and c["length"] == 28
    assert c["caption"].startswith("Lacy can't believe it") and "#lacyclips" in c["caption"]


def test_stage_files_and_render(tmp_path):
    db, cfg, cid = _setup(tmp_path)
    clips = report_clips(db, cfg, iso(datetime.now(timezone.utc) - timedelta(hours=24)),
                         iso(datetime.now(timezone.utc) + timedelta(minutes=1)))
    folder = tmp_path / "Ready to post" / "2026-12-04"
    made = stage_files(clips, folder)
    assert len(made) == 1 and made[0].read_bytes() == b"video"
    txt = made[0].with_suffix(".txt").read_text(encoding="utf-8")
    assert "#lacyclips" in txt and "contentrewards.com/c/campaigns/c1" in txt
    md = render_report(datetime(2026, 12, 4, 16, 0), clips, iso(), folder, datetime(2026, 12, 4, 16, 0))
    assert "**1 clip ready**, 1 for paid campaigns." in md
    assert "Lacy Clipping ($1.50/1K)" in md and "```" in md and "Huge payoff." in md


def test_empty_report(tmp_path):
    md = render_report(datetime(2026, 12, 4, 16), [], iso(), tmp_path, datetime(2026, 12, 4, 16))
    assert "No new clips this time" in md


# ---------------------------------------------------------------- per-clip facecam check
def _renderer_with_faces(monkeypatch, faces_per_frame):
    import clipbot.clipper.render as R
    import clipbot.clipper.facecam as F
    seq = iter(faces_per_frame)
    monkeypatch.setattr(R, "grab_frame", lambda *a, **k: Path("x.jpg"))
    monkeypatch.setattr(F, "faces_in", lambda p: next(seq))
    monkeypatch.setattr(F, "MODEL", Path(__file__))                     # "model exists"
    return R.Renderer.__new__(R.Renderer), R


def test_saved_box_kept_when_face_is_inside(monkeypatch):
    r, R = _renderer_with_faces(monkeypatch, [[{"cx": .1, "cy": .1, "w": .05, "h": .08, "score": .9}]] * 3)
    saved = {"x": 0, "y": 0, "w": .27, "h": .27}
    box, layout = r._box_for_clip({"video_id": "1"}, {"id": 1, "auto": 1}, 0, 30, saved, "stacked", "ffmpeg")
    assert box == saved and layout == "stacked"


def test_new_box_and_facecam_layout_when_scene_changed(monkeypatch):
    big = {"cx": .5, "cy": .45, "w": .2, "h": .35, "score": .95}            # full-screen camera now
    r, R = _renderer_with_faces(monkeypatch, [[big]] * 3)
    box, layout = r._box_for_clip({"video_id": "1"}, {"id": 1, "auto": 1}, 0, 30, {"x": 0, "y": 0, "w": .27, "h": .27},
                                  "stacked", "ffmpeg")
    assert layout == "facecam"
    assert abs(box["w"] * 16 / 9 - box["h"]) < 0.01                      # square on screen: nothing gets cut
    assert box["x"] < big["cx"] < box["x"] + box["w"] and box["h"] > 0.7


def test_face_only_box_hugs_an_edge_cam_and_ignores_broadcast_faces(monkeypatch):
    # Janky-style: small cam cut out in the bottom-left corner, NFL players' faces come and go in the broadcast
    cam = {"cx": .15, "cy": .77, "w": .09, "h": .18, "score": .92}
    player = {"cx": .48, "cy": .43, "w": .18, "h": .38, "score": .94}
    frames = [[cam], [cam, player], [cam, player], [cam], [cam]]
    r, R = _renderer_with_faces(monkeypatch, frames)
    saved = {"x": 0, "y": .4, "w": .6, "h": .6, "auto": True}             # old, too-wide auto box
    box, layout = r._box_for_clip({"video_id": "1"}, {"id": 1, "auto": 1}, 0, 30, saved, "facecam", "ffmpeg")
    assert layout == "facecam"
    assert box["x"] < .15 < box["x"] + box["w"] and box["x"] + box["w"] < .3   # whole cam, no field beside it
    assert box["y"] + box["h"] <= 1.0001 and box["y"] > .5


def test_pick_prefers_the_usual_cam_spot_on_a_tie():
    from clipbot.clipper.facecam import pick_camera_face
    cam = {"cx": .15, "cy": .78, "w": .09, "h": .17, "score": .9}
    player = {"cx": .49, "cy": .45, "w": .18, "h": .4, "score": .94}
    f = pick_camera_face([[cam], [cam, player], [player]], prefer={"x": 0, "y": .4, "w": .6, "h": .6})
    assert f["cx"] == .15


def test_drawn_box_is_kept_for_face_only(monkeypatch):
    cam = {"cx": .15, "cy": .77, "w": .09, "h": .18, "score": .92}
    r, R = _renderer_with_faces(monkeypatch, [[cam]] * 5)
    drawn = {"x": 0, "y": .5, "w": .3, "h": .5}
    box, _ = r._box_for_clip({"video_id": "1"}, {"id": 1, "auto": 1}, 0, 30, drawn, "facecam", "ffmpeg")
    assert box == drawn


def test_sports_spreads_to_nearby_moments_and_rerenders_face_only(tmp_path):
    from types import SimpleNamespace
    from clipbot.db import DB
    from clipbot.moments.pipeline import MomentFinder
    db = DB(":memory:")
    mk = lambda seg, sp: db.insert_moment({"user_login": "jankyrondo", "video_id": "v1", "segment_start": seg,
                                           "signal_ts": iso(), "status": "scored", "sports_reaction": sp})
    quiet, far, loud = mk(19278, 0), mk(5000, 0), mk(19429, 1)
    out = tmp_path / "c.mp4"
    out.write_bytes(b"x")
    cid = db.insert_clip({"moment_id": quiet, "user_login": "jankyrondo", "start_sec": 0, "end_sec": 30,
                          "layout": "centered", "status": "done", "output_path": str(out)})
    assert db.sports_nearby("v1", 19278, exclude_id=quiet) and not db.sports_nearby("v1", 5000, exclude_id=far)
    MomentFinder._protect_neighbors(SimpleNamespace(db=db), db.get_moment(loud), 19429)
    c = db.get_clip(cid)
    assert c["layout"] == "facecam" and c["status"] == "queued" and not out.exists()
    assert db.get_moment(quiet)["sports_reaction"] == 1 and db.get_moment(far)["sports_reaction"] == 0


def test_auto_clip_skipped_without_face(monkeypatch):
    r, R = _renderer_with_faces(monkeypatch, [[], [], []])
    with pytest.raises(R.SkipClip):
        r._box_for_clip({"video_id": "1"}, {"id": 1, "auto": 1}, 0, 30, {"x": 0, "y": 0, "w": .27, "h": .27}, "facecam", "f")
    r2, _ = _renderer_with_faces(monkeypatch, [[], [], []])
    saved = {"x": 0, "y": 0, "w": .27, "h": .27}
    assert r2._box_for_clip({"video_id": "1"}, {"id": 2, "auto": 0}, 0, 30, saved, "facecam", "f") == (saved, "facecam")


def test_clip_lists_every_campaign_for_the_streamer(tmp_path):
    from clipbot.compliance import campaigns_for
    db, cfg, cid = _setup(tmp_path)
    db.upsert_campaign({"id": "c2", "source": "t", "name": "Lacy Highlights $3 CPM", "brand": "Other", "category": "Streamer",
                        "type": "cpm", "rate_per_1k": 3.0, "budget_total": 100, "budget_remaining": 100, "platforms": "[]",
                        "requires_application": 0, "description": "Clip Lacy. Use #lacyhighlights", "url": "https://x/c2",
                        "status": "active", "matched": 1, "match_reason": "", "linked_streamers": "[]", "score": 40})
    names = [c["name"] for c in campaigns_for("lacy", db, "Lacy")]
    assert names == ["Lacy Highlights $3 CPM", "Lacy Clipping"]                    # best paying first
    clips = report_clips(db, cfg, iso(datetime.now(timezone.utc) - timedelta(hours=24)),
                         iso(datetime.now(timezone.utc) + timedelta(minutes=1)))
    c = clips[0]
    assert len(c["campaigns"]) == 2 and "#lacyclips" in c["caption"] and "#lacyhighlights" in c["caption"]
    made = stage_files(clips, tmp_path / "out")
    txt = made[0].with_suffix(".txt").read_text(encoding="utf-8")
    assert "each of these campaigns" in txt and "https://x/c2" in txt and "contentrewards.com/c/campaigns/c1" in txt


def test_only_focus_streamers_get_auto_clipped():
    from types import SimpleNamespace
    from clipbot.db import DB
    from clipbot.moments.pipeline import MomentFinder
    db = DB(":memory:")
    cfg = SimpleNamespace(raw={"clipper": {"auto_draft_min_score": 40, "focus_streamers": ["Jynxzi", "kaicenat"]}})
    mf = SimpleNamespace(cfg=cfg, db=db, _auto_facecam=lambda m: None)
    mf.focus_streamers = lambda: MomentFinder.focus_streamers(mf)
    mk = lambda login: db.get_moment(db.insert_moment({"user_login": login, "signal_ts": iso(), "status": "scored",
                                                       "category": "Rainbow Six Siege", "segment_start": 10,
                                                       "best_start": 10, "best_end": 30}))
    assert MomentFinder._maybe_auto_draft(mf, mk("lacy"), 90) == ""
    assert not db.query("SELECT 1 FROM clips")
    MomentFinder._maybe_auto_draft(mf, mk("jynxzi"), 90)
    assert db.query("SELECT user_login FROM clips") == [{"user_login": "jynxzi"}]
