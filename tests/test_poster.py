import hashlib
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from clipbot.db import DB, iso
from clipbot.obsidian.writer import render_weekly, weekly_note_relpath
from clipbot.poster.compose import (build_caption, default_hashtags, extract_hashtags, missing_required,
                                    normalize_tags, post_earnings, youtube_title)
from clipbot.poster.manager import due_milestones, needs_refresh
from clipbot.poster.tiktok import MB, chunk_ranges, match_post, pkce_pair, plan_chunks


# ---------------------------------------------------------------- captions & hashtags
def test_extract_and_normalize_hashtags():
    assert extract_hashtags("Use #KaiCenat and #clips, not email@x.com #kaicenat") == ["#KaiCenat", "#clips"]
    assert normalize_tags("clips, #Streamer  #clips bad-tag #x") == ["#clips", "#Streamer"]


def test_required_tags_always_kept_first():
    tags = default_hashtags("Kai Cenat", True, ["#ad", "#kaicampaign"], ["clips", "viral"], limit=4)
    assert tags[:2] == ["#ad", "#kaicampaign"]
    assert "#kaicenat" in tags and len(tags) == 4
    many = [f"#req{i}" for i in range(10)]
    assert default_hashtags("x", False, many, ["clips"], limit=4)[:10] == many    # never drops required


def test_caption_title_and_missing():
    cap = build_caption("He did NOT see that", ["#lacy", "#clips"])
    assert cap == "He did NOT see that\n\n#lacy #clips"
    assert missing_required(cap, ["#lacy", "#ad"]) == ["#ad"]
    assert missing_required(cap, ["#LACY"]) == []                                # case-insensitive
    assert youtube_title("x" * 200).endswith(" #Shorts") and len(youtube_title("x" * 200)) == 100
    assert youtube_title("Big W #Shorts") == "Big W #Shorts"


# ---------------------------------------------------------------- earnings
def test_post_earnings_cap_fee_and_empty():
    assert post_earnings(250_000, 2.0, None) == (500.0, 450.0)
    assert post_earnings(250_000, 2.0, 100.0) == (100.0, 90.0)                    # capped per post
    assert post_earnings(None, 2.0, 100) == (0.0, 0.0)
    assert post_earnings(5000, None, None) == (0.0, 0.0)


# ---------------------------------------------------------------- TikTok helpers
def test_pkce_is_hex_sha256():
    v, c = pkce_pair()
    assert 43 <= len(v) <= 128 and c == hashlib.sha256(v.encode()).hexdigest()


def test_chunk_plan_follows_tiktok_rules():
    assert plan_chunks(3 * MB) == (3 * MB, 1)                                     # under 5MB: one chunk
    assert plan_chunks(40 * MB) == (40 * MB, 1)                                   # up to 64MB: one chunk
    size, count = plan_chunks(150 * MB)
    assert size == 10 * MB and count == 15
    r = chunk_ranges(150 * MB + 123, 10 * MB, 15)
    assert r[0] == (0, 10 * MB - 1) and r[-1][1] == 150 * MB + 122                # last chunk absorbs the rest
    with pytest.raises(Exception):
        plan_chunks(0)


def test_match_tiktok_post_after_sending():
    vids = [{"id": "1", "create_time": 1000}, {"id": "2", "create_time": 5000}, {"id": "3", "create_time": 6000}]
    assert match_post(4950, vids, set())["id"] == "2"
    assert match_post(4950, vids, {"2"})["id"] == "3"
    assert match_post(9000, vids, set()) is None


# ---------------------------------------------------------------- view milestones
def test_milestones_and_refresh():
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    p = {"posted_at": iso(now - timedelta(hours=30)), "external_id": "x", "views_1h": None, "views_24h": None,
         "views_7d": None, "views_checked_at": None}
    assert due_milestones(p, now) == ["views_1h", "views_24h"]
    assert needs_refresh(p, now)
    p.update(views_1h=10, views_24h=500, views_checked_at=iso(now - timedelta(hours=1)))
    assert due_milestones(p, now) == [] and not needs_refresh(p, now)
    assert not needs_refresh({"posted_at": None}, now)


# ---------------------------------------------------------------- weekly report
def test_weekly_report():
    posts = [
        {"status": "posted", "platform": "tiktok", "views_latest": 200_000, "views_1h": 900, "views_24h": 50_000,
         "rate_per_1k": 1.5, "cap_per_clip": 200, "campaign_name": "Lacy Clipping", "campaign_type": "cpm",
         "hook": "Lacy can't believe it", "user_name": "Lacy", "posted_at": "2026-12-02T20:00:00+00:00",
         "url": "https://www.tiktok.com/@me/video/1", "submitted": 1},
        {"status": "posted", "platform": "youtube", "views_latest": 10_000, "rate_per_1k": 2.0, "cap_per_clip": None,
         "campaign_name": "Emiru", "campaign_type": "cpm", "hook": "Emiru hook", "user_name": "Emiru",
         "posted_at": "2026-12-03T20:00:00+00:00", "submitted": 0},
        {"status": "posted", "platform": "tiktok", "views_latest": 50_000, "campaign_name": "Pool", "campaign_type": "pool",
         "user_name": "Lacy", "posted_at": "2026-12-03T21:00:00+00:00"},
        {"status": "in_drafts", "platform": "tiktok", "user_name": "Kai", "queued_at": "2026-12-04T10:00:00+00:00"},
    ]
    md = render_weekly(date(2026, 11, 30), posts, work_seconds=2 * 3600, generated_at=datetime(2026, 12, 4))
    # Lacy: min(200k/1000*1.5=300, cap 200)=200 -> 180 net; Emiru: 20 -> 18 net; pool not counted
    assert "$198.00 net ($220.00 before fee)" in md
    assert "**$99.00/h**" in md
    assert "| Pool | 1 | 50,000 | pool | pool |" in md
    assert md.index("Lacy can't believe it") < md.index("Emiru hook")             # best hooks by views
    assert "(1 not live yet)" in md and "**Lacy**: 250,000 views" in md
    assert weekly_note_relpath(date(2026, 11, 30)) == "Weekly/2026-W49.md"


def test_weekly_report_empty_and_no_time():
    md = render_weekly(date(2026, 11, 30), [], 0, datetime(2026, 12, 1))
    assert "No posts this week yet" in md and "n/a (no time logged)" in md


# ---------------------------------------------------------------- Approve & Post API
class FakePlatform:
    def __init__(self, name, connected=True):
        self.name, self.label, self._c = name, name.title(), connected

    def connected(self):
        return self._c

    def configured(self):
        return True, ""


@pytest.fixture
def api(tmp_path):
    from fastapi.testclient import TestClient
    from clipbot.dashboard.app import create_app
    db = DB(":memory:")
    db.upsert_campaign({"id": "c1", "source": "t", "name": "Lacy Clipping", "brand": "Reach", "category": "Streamer",
                        "type": "cpm", "rate_per_1k": 1.5, "budget_total": 100, "budget_remaining": 100,
                        "platforms": '["tiktok"]', "requires_application": 0, "description": "Use #lacyclips please",
                        "url": "https://x", "status": "active", "matched": 1, "match_reason": "",
                        "linked_streamers": '["lacy"]', "score": 50})
    mid = db.insert_moment({"user_login": "lacy", "user_name": "Lacy", "video_id": "9", "status": "scored",
                            "signal_ts": "2026-12-02T20:00:00+00:00", "title": "FNCS rant", "sports_reaction": 1})
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x" * 100)
    cid = db.insert_clip({"moment_id": mid, "user_login": "lacy", "start_sec": 0, "end_sec": 20, "layout": "facecam",
                          "hook": "Lacy can't believe it", "status": "done", "output_path": str(f)})
    poster = SimpleNamespace(platforms={"tiktok": FakePlatform("tiktok"), "youtube": FakePlatform("youtube", False)},
                             tiktok_pending=lambda: 0,
                             accounts=lambda: [{"platform": "tiktok", "connected": True, "pending_drafts": 0, "pending_limit": 5}])
    cfg = SimpleNamespace(raw={"compliance": {}, "poster": {"default_hashtags": ["clips"]}})
    eng = SimpleNamespace(db=db, cfg=cfg, status={}, moments=None, poster=poster)
    return TestClient(create_app(eng)), db, cid


def test_compose_prefills_campaign_and_required_tags(api):
    c, db, cid = api
    j = c.get(f"/api/clips/{cid}/compose").json()
    assert j["campaign_id"] == "c1" and j["text"] == "Lacy can't believe it"
    assert j["hashtags"].startswith("#lacyclips") and "#lacy" in j["hashtags"]
    assert j["campaigns"][0]["required_tags"] == ["#lacyclips"]


def test_post_requires_connected_platform_and_required_tags(api):
    c, db, cid = api
    r = c.post(f"/api/clips/{cid}/post", json={"platforms": ["youtube"], "text": "x", "hashtags": "#lacyclips"})
    assert r.status_code == 400 and "isn't connected" in r.json()["detail"]
    r = c.post(f"/api/clips/{cid}/post", json={"platforms": ["tiktok"], "campaign_id": "c1", "text": "x", "hashtags": "#clips"})
    assert r.status_code == 400 and "#lacyclips" in r.json()["detail"]
    r = c.post(f"/api/clips/{cid}/post", json={"platforms": ["tiktok"], "campaign_id": "c1", "text": "Big W",
                                               "hashtags": "#lacyclips #clips"})
    assert r.status_code == 200
    post = db.get_post(r.json()["post_ids"][0])
    assert post["status"] == "queued" and post["caption"] == "Big W\n\n#lacyclips #clips"
    r = c.post(f"/api/clips/{cid}/post", json={"platforms": ["tiktok"], "campaign_id": "c1", "text": "again",
                                               "hashtags": "#lacyclips"})
    assert r.status_code == 200                                                     # unposted draft is replaced
    assert [p["status"] for p in db.query("SELECT status FROM posts ORDER BY id")] == ["cancelled", "queued"]
    db.execute("UPDATE posts SET status='posted' WHERE status='queued'")
    r = c.post(f"/api/clips/{cid}/post", json={"platforms": ["tiktok"], "campaign_id": "c1", "text": "again2",
                                               "hashtags": "#lacyclips"})
    assert r.status_code == 400                                                     # but never re-post a live clip


def test_paste_link_and_mark_submitted(api):
    c, db, cid = api
    pid = db.insert_post({"clip_id": cid, "platform": "tiktok", "status": "in_drafts", "campaign_id": "c1"})
    assert c.post(f"/api/posts/{pid}/link", json={"url": "https://evil.example/x"}).status_code == 400
    assert c.post(f"/api/posts/{pid}/link", json={"url": "https://www.tiktok.com/@me/video/7412"}).status_code == 200
    p = db.get_post(pid)
    assert p["status"] == "posted" and p["external_id"] == "7412"
    c.post(f"/api/posts/{pid}/submitted")
    assert db.get_post(pid)["submitted"] == 1


def test_worktime_is_capped(api):
    c, db, _ = api
    c.post("/api/worktime", json={"seconds": 99999})
    today = date.today().isoformat()
    assert db.work_seconds(today, today) == 120


# ---------------------------------------------------------------- manual views (TikTok without video.list)
def test_manual_view_fields_fill_due_milestones():
    from clipbot.poster.manager import manual_view_fields
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    post = {"posted_at": iso(now - timedelta(hours=2)), "views_1h": None, "views_24h": None, "views_7d": None}
    f = manual_view_fields(post, 1234, now)
    assert f["views_latest"] == 1234 and f["views_1h"] == 1234 and "views_24h" not in f


def test_manual_views_endpoint(api):
    c, db, cid = api
    pid = db.insert_post({"clip_id": cid, "platform": "tiktok", "status": "in_drafts"})
    assert c.post(f"/api/posts/{pid}/views", json={"views": 50}).status_code == 400        # not live yet
    db.update_post(pid, status="posted", posted_at=iso(datetime.now(timezone.utc) - timedelta(hours=3)))
    assert c.post(f"/api/posts/{pid}/views", json={"views": "abc"}).status_code == 400
    assert c.post(f"/api/posts/{pid}/views", json={"views": "12,500"}).status_code == 200
    p = db.get_post(pid)
    assert p["views_latest"] == 12500 and p["views_1h"] == 12500 and p["views_24h"] is None


def test_tiktok_scopes_default_and_config():
    from clipbot.poster.tiktok import TikTok
    t = TikTok(SimpleNamespace(raw={}, secret=lambda k: ""), None)
    assert t.scopes == ["video.upload"]
    t2 = TikTok(SimpleNamespace(raw={"poster": {"tiktok_scopes": ["video.upload", "video.list"]}}, secret=lambda k: ""), None)
    assert t2.scopes == ["video.upload", "video.list"]


# ---------------------------------------------------------------- likes / comments / shares
def test_engagement_rate():
    from clipbot.poster.compose import engagement_rate
    assert engagement_rate(10_000, 800, 100, 100) == 10.0
    assert engagement_rate(0, 5, 5, 5) is None
    assert engagement_rate(1000, None, None, None) is None
    assert engagement_rate(1000, 50, None, None) == 5.0          # YouTube: no shares


def test_weekly_report_shows_engagement():
    posts = [{"status": "posted", "platform": "tiktok", "views_latest": 10_000, "likes_latest": 800,
              "comments_latest": 100, "shares_latest": 100, "hook": "Big W", "user_name": "Lacy",
              "posted_at": "2026-12-02T20:00:00+00:00"}]
    md = render_weekly(date(2026, 11, 30), posts, 0, datetime(2026, 12, 3))
    assert "800 / 100 / 100 (10.0% engagement)" in md
    assert "**10,000 views** (10.0% engagement)" in md
    assert "| 800 | 100 | 100 |" in md


def test_default_stats_wraps_views():
    from clipbot.poster.base import Platform

    class P(Platform):
        name = "x"
        def configured(self): return True, ""
        def connect(self): pass
        def publish(self, *a): pass
        def views(self, ids): return {i: 5 for i in ids}
    assert P(None, None).stats(["a"]) == {"a": {"views": 5, "likes": None, "comments": None, "shares": None}}


# ---------------------------------------------------------------- posting manually
def test_manual_post_records_and_waits_for_link(api):
    c, db, cid = api
    r = c.post(f"/api/clips/{cid}/manual", json={"platform": "tiktok", "campaign_id": "c1", "text": "Big W",
                                                 "hashtags": "#clips"})
    assert r.status_code == 400 and "#lacyclips" in r.json()["detail"]          # campaign tags still enforced
    r = c.post(f"/api/clips/{cid}/manual", json={"platform": "tiktok", "campaign_id": "c1", "text": "Big W",
                                                 "hashtags": "#lacyclips"})
    assert r.status_code == 200 and r.json()["caption"] == "Big W\n\n#lacyclips"
    p = db.get_post(r.json()["post_id"])
    assert p["status"] == "manual" and p["sent_at"]
    assert c.post(f"/api/clips/{cid}/manual", json={"platform": "tiktok", "text": "x"}).status_code == 200   # replaces unposted
    assert db.get_post(p["id"])["status"] == "cancelled"
    c.post(f"/api/posts/{p['id']}/link", json={"url": "https://www.tiktok.com/@clipbot10/video/7500"})
    assert db.get_post(p["id"])["status"] == "posted"


def test_manual_posts_get_linked_automatically():
    from clipbot.poster.manager import PostManager
    db = DB(":memory:")
    pid = db.insert_post({"clip_id": 1, "platform": "tiktok", "status": "manual"})
    db.update_post(pid, sent_at="2026-12-03T23:00:00+00:00")
    sent = datetime(2026, 12, 3, 23, tzinfo=timezone.utc).timestamp()

    class FakeTT:
        def connected(self): return True
        def can_read_videos(self): return True
        def upload_status(self, _): return "", ""
        def list_public_videos(self):
            return [{"id": "777", "create_time": int(sent) + 300, "share_url": "https://www.tiktok.com/@x/video/777",
                     "view_count": 42, "like_count": 5, "comment_count": 1, "share_count": 0}]
    m = PostManager.__new__(PostManager)
    m.db, m.platforms = db, {"tiktok": FakeTT()}
    m._link_tiktok()
    p = db.get_post(pid)
    assert p["status"] == "posted" and p["external_id"] == "777" and p["views_latest"] == 42 and p["likes_latest"] == 5

# ---------------------------------------------------------------- posts you made by hand get recognised
def test_match_clip_to_caption():
    from clipbot.poster.manager import match_clip_to_caption
    clips = [{"id": 1, "hook": "Lacy can't believe FNCS picked Super Bowl day"},
             {"id": 2, "hook": "Drake pulls up and Lacy loses it"}]
    assert match_clip_to_caption("Lacy can't believe FNCS picked Super Bowl day 😭\n\n#lacyclips #fortnite", clips)["id"] == 1
    assert match_clip_to_caption("drake pulls up and lacy LOSES it!! #clips", clips)["id"] == 2
    assert match_clip_to_caption("my cat doing a backflip #fyp", clips) is None
    assert match_clip_to_caption("", clips) is None


def test_adopt_manual_posts_creates_tracked_post():
    from clipbot.poster.manager import PostManager
    db = DB(":memory:")
    mid = db.insert_moment({"user_login": "lacy", "user_name": "Lacy", "status": "scored", "signal_ts": iso()})
    cid = db.insert_clip({"moment_id": mid, "user_login": "lacy", "start_sec": 0, "end_sec": 20, "layout": "facecam",
                          "hook": "Drake pulls up and Lacy loses it", "status": "done", "output_path": "x.mp4"})
    m = PostManager.__new__(PostManager)
    m.db, m.cfg = db, SimpleNamespace(raw={"compliance": {}}, watchlist=[])
    vids = [{"id": "9001", "create_time": 1796300000, "share_url": "https://www.tiktok.com/@x/video/9001",
             "video_description": "Drake pulls up and Lacy loses it #lacyclips", "view_count": 1200, "like_count": 80}]
    assert m.adopt_manual_posts(vids) == 1
    p = db.query("SELECT * FROM posts")[0]
    assert p["clip_id"] == cid and p["status"] == "posted" and p["external_id"] == "9001" and p["views_latest"] == 1200
    assert m.adopt_manual_posts(vids) == 0                                   # not adopted twice


def test_clips_list_shows_campaign_link_and_marks_submitted(api):
    c, db, cid = api
    row = next(r for r in c.get("/api/clips").json() if r["id"] == cid)
    assert row["campaign"]["name"] == "Lacy Clipping" and row["campaign"]["url"] == "https://x"
    assert row["caption"].startswith("Lacy can't believe it") and "#lacyclips" in row["caption"]
    assert row["posted"] is False and row["submitted"] is False
    assert c.post(f"/api/clips/{cid}/submitted").json()["submitted"] is True          # creates a manual post record
    row = next(r for r in c.get("/api/clips").json() if r["id"] == cid)
    assert row["submitted"] is True and row["posted"] is True
    assert c.post(f"/api/clips/{cid}/submitted").json()["submitted"] is False         # toggles back


def test_still_running_campaigns_never_flip_to_unlisted():
    from clipbot.engine import Engine
    db = DB(":memory:")
    for cid, matched in (("keep", 1), ("gone", 1), ("other", 0)):
        db.upsert_campaign({"id": cid, "source": "content_rewards", "name": cid, "brand": "", "category": "Streamer",
                            "type": "cpm", "rate_per_1k": 1, "budget_total": 100, "budget_remaining": 100,
                            "platforms": "[]", "requires_application": 0, "description": "", "url": "", "status": "active",
                            "matched": matched, "match_reason": "", "linked_streamers": "[]", "score": 1})
    scanner = SimpleNamespace(source="content_rewards",
                              check_campaign=lambda cid: {"status": "active"} if cid == "keep" else {"status": "paused"})
    eng = Engine.__new__(Engine); eng.db = db
    keep = eng._still_running(scanner, seen=set())
    assert keep == {"keep"}
    db.mark_unlisted("content_rewards", keep)
    status = {r["id"]: r["status"] for r in db.query("SELECT id, status FROM campaigns")}
    assert status == {"keep": "active", "gone": "ended", "other": "not_listed"}



def test_topic_matching_with_your_own_captions():
    from clipbot.poster.manager import match_clip_to_caption
    clips = [{"id": 2, "user_login": "lacy", "user_name": "Lacy", "hook": "Lacy can't believe FNCS picked Super Bowl day",
              "moment_title": "Lacy FNCS clashes with Super Bowl rant"},
             {"id": 6, "user_login": "lacy", "user_name": "Lacy", "hook": "Rapid wins it and Lacy loses it",
              "moment_title": "Lacy reacts to Rapid winning CLIX tournament 1v1"},
             {"id": 1, "user_login": "lacy", "user_name": "Lacy", "hook": "Wait, Lacy wants Twitch's CEO job?",
              "moment_title": "Lacy Twitch CEO platform riff"}]
    # the real captions you wrote
    assert match_clip_to_caption("Lacy is pissed the super bowl and FNCS is on valentine's day. says he", clips)["id"] == 2
    assert match_clip_to_caption("Rapid with the kill! - - - - #lacy #lacyclips #ClipBottttt", clips)["id"] == 6
    assert match_clip_to_caption("lacy goes crazy #lacy #fyp", clips) is None              # too vague: no guess


def test_link_tiktok_matches_several_drafts_by_topic_not_time():
    from clipbot.poster.manager import PostManager
    db = DB(":memory:")
    ids = {}
    for key, title, hook in (("bowl", "Lacy FNCS clashes with Super Bowl rant", "Lacy can't believe FNCS picked Super Bowl day"),
                             ("rapid", "Lacy reacts to Rapid winning CLIX tournament 1v1", "Rapid wins it and Lacy loses it")):
        mid = db.insert_moment({"user_login": "lacy", "user_name": "Lacy", "title": title, "status": "scored", "signal_ts": iso()})
        cid = db.insert_clip({"moment_id": mid, "user_login": "lacy", "start_sec": 0, "end_sec": 20, "layout": "centered",
                              "hook": hook, "status": "done", "output_path": "x.mp4"})
        ids[key] = db.insert_post({"clip_id": cid, "platform": "tiktok", "status": "in_drafts"})
        db.update_post(ids[key], sent_at="2026-12-04T18:00:00+00:00")
    t0 = int(datetime(2026, 12, 4, 18, 5, tzinfo=timezone.utc).timestamp())
    videos = [{"id": "A", "create_time": t0, "video_description": "Rapid with the kill! #lacy", "share_url": "u/A"},       # posted first
              {"id": "B", "create_time": t0 + 60, "video_description": "Lacy is pissed the super bowl and FNCS clash", "share_url": "u/B"}]

    class FakeTT:
        def connected(self): return True
        def can_read_videos(self): return True
        def list_public_videos(self): return videos
        def upload_status(self, _): return "", ""
    m = PostManager.__new__(PostManager)
    m.db, m.cfg, m.platforms = db, SimpleNamespace(raw={"compliance": {}}, watchlist=[]), {"tiktok": FakeTT()}
    m._link_tiktok()
    assert db.get_post(ids["rapid"])["external_id"] == "A" and db.get_post(ids["bowl"])["external_id"] == "B"


def test_submit_button_sets_submitted_without_toggling(api):
    """The dashboard's Submit buttons call ?set=1: clicking twice keeps it submitted; Undo sends set=0."""
    c, db, cid = api
    pid = db.insert_post({"clip_id": cid, "platform": "tiktok", "status": "posted"})
    for _ in range(2):
        assert c.post(f"/api/clips/{cid}/submitted?set=1").json()["submitted"] is True
        assert db.get_post(pid)["submitted"] == 1
    assert c.post(f"/api/clips/{cid}/submitted?set=0").json()["submitted"] is False
    assert db.get_post(pid)["submitted"] == 0
    for _ in range(2):
        assert c.post(f"/api/posts/{pid}/submitted?set=1").json()["submitted"] is True
    assert db.get_post(pid)["submitted"] == 1
