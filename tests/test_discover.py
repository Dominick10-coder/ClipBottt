from types import SimpleNamespace

import pytest

from clipbot.db import DB
from clipbot.monitor.youtube import YouTubeError, YouTubeLive


class FakeResp:
    def __init__(self, body, status=200):
        self._b, self.status_code, self.content, self.text = body, status, b"x", str(body)

    def json(self):
        return self._b


class FakeHttp:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        if url.endswith("/search"):
            q = params["q"]
            return FakeResp({"items": [{"id": {"videoId": "v1"}}, {"id": {"videoId": "v2" if q == "a" else "v3"}}]})
        return FakeResp({"items": [
            {"id": "v1", "snippet": {"channelId": "c1", "channelTitle": "Big", "title": "NBA watch party"},
             "liveStreamingDetails": {"concurrentViewers": "9000", "actualStartTime": "2026-12-03T20:00:00Z"}},
            {"id": "v2", "snippet": {"channelId": "c2", "channelTitle": "Ended", "title": "x"},
             "liveStreamingDetails": {"concurrentViewers": "50", "actualEndTime": "2026-12-03T21:00:00Z"}},
            {"id": "v3", "snippet": {"channelId": "c3", "channelTitle": "Small", "title": "gaming"},
             "liveStreamingDetails": {"concurrentViewers": "700"}},
        ]})


def test_youtube_search_dedupes_skips_ended_and_sorts():
    http = FakeHttp()
    res = YouTubeLive(http, "KEY").search_live(["a", "b"])
    assert [s.video_id for s in res] == ["v1", "v3"]            # v2 ended; sorted by viewers
    assert res[0].viewers == 9000 and res[0].url.endswith("v1")
    assert sum(1 for u, _ in http.calls if u.endswith("/search")) == 2
    assert all(p["key"] == "KEY" for _, p in http.calls)


def test_youtube_needs_key():
    with pytest.raises(YouTubeError):
        YouTubeLive(FakeHttp(), "")


def _stream(db, sid, platform, login, viewers, watch=0, camp=None):
    db.upsert_stream({"stream_id": sid, "platform": platform, "user_id": "", "user_login": login, "user_name": login,
                      "title": "t", "category": "c", "viewers": viewers, "started_at": "", "thumbnail_url": "",
                      "is_watchlist": watch, "is_sports_reaction": 0, "sports_relevance": 0, "restream_risk": 0,
                      "reasons": "", "campaign_id": camp, "score": 1})


def test_offline_marking_is_per_platform():
    db = DB(":memory:")
    _stream(db, "t1", "twitch", "a", 10)
    _stream(db, "yt:1", "youtube", "yt:c", 10)
    db.mark_offline(set(), "twitch")
    assert [s["stream_id"] for s in db.live_streams()] == ["yt:1"]


def test_watch_list_helpers():
    db = DB(":memory:")
    db.set_watch("twitch", "kai", True)
    db.set_watch("twitch", "lacy", True)
    db.set_watch("twitch", "kai", False)
    assert db.watch_extra("twitch") == ["lacy"] and db.watch_extra("youtube") == []


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from clipbot.dashboard.app import create_app
    db = DB(":memory:")
    _stream(db, "t1", "twitch", "bigstreamer", 90000)
    _stream(db, "t2", "twitch", "mine", 500, watch=1)
    _stream(db, "yt:abc", "youtube", "yt:chan", 3000)
    cfg = SimpleNamespace(raw={}, watchlist=["mine"], secret=lambda k: "")
    eng = SimpleNamespace(db=db, cfg=cfg, status={}, moments=None)
    return TestClient(create_app(eng)), db


def test_planets_put_watched_first_and_discover_lists_all(client):
    c, db = client
    st = c.get("/api/status").json()
    assert [p["login"] for p in st["live"]][:1] == ["mine"]
    assert st["watched_live"] == 1 and st["discovered_live"] == 2
    d = c.get("/api/discover").json()
    assert [r["login"] for r in d["rows"]] == ["bigstreamer", "yt:chan", "mine"]
    assert d["rows"][1]["url"] == "https://www.youtube.com/watch?v=abc" and not d["youtube_enabled"]
    assert c.get("/api/discover?platform=youtube").json()["counts"] == {"twitch": 0, "youtube": 1}


def test_watch_button(client):
    c, db = client
    assert c.post("/api/watch", json={"platform": "twitch", "login": "BigStreamer", "on": True}).status_code == 200
    assert db.watch_extra("twitch") == ["bigstreamer"]
    assert c.post("/api/watch", json={"platform": "youtube", "login": "yt:chan", "on": True}).json()["watching"] == ["chan"]
    assert c.post("/api/watch", json={"platform": "kick", "login": "x"}).status_code == 400


def test_allow_button_and_compliance(client):
    c, db = client
    from clipbot import compliance
    assert not compliance.check("bigstreamer", db, SimpleNamespace(raw={}), "")[0]
    assert c.post("/api/allow", json={"login": "BigStreamer", "on": True}).json()["allowed"] == ["bigstreamer"]
    ok, why = compliance.check("bigstreamer", db, SimpleNamespace(raw={}), "")
    assert ok and why == "allowed by you"
    assert "bigstreamer" in db.watch_extra("twitch")
    assert c.post("/api/allow", json={"login": "yt:chan"}).status_code == 400
    c.post("/api/allow", json={"login": "bigstreamer", "on": False})
    assert not compliance.check("bigstreamer", db, SimpleNamespace(raw={}), "")[0]

def test_skip_streamers_beats_campaign():
    from types import SimpleNamespace
    from clipbot import compliance
    from clipbot.db import DB
    db = DB(":memory:")
    cfg = SimpleNamespace(raw={"compliance": {"skip_streamers": ["emiru"], "allowed_streamers": ["emiru"]}})
    ok, why = compliance.check("Emiru", db, cfg, "Emiru")
    assert not ok and "skipped" in why
