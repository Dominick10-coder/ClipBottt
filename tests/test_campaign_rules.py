"""Campaigns that only pay for certain streams: reading the rule, matching clips to it, and the override."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

from clipbot.campaign_rules import describe, refresh_rules, rule_links, stream_fits, stream_info
from clipbot.compliance import campaigns_for
from clipbot.db import DB


def _db_with_campaign(rule=None, desc="Clip Emiru's stream on November 29th only."):
    db = DB(":memory:")
    db.upsert_campaign({"id": "c1", "source": "content_rewards", "name": "Emiru Clipping", "brand": "", "type": "cpm",
                        "rate_per_1k": 1.5, "description": desc, "url": "https://x/c1", "status": "active",
                        "matched": 1, "match_reason": "", "linked_streamers": json.dumps(["emiru"]), "score": 1,
                        "platforms": "[]"})
    if rule:
        db.set_stream_rule("c1", rule)
    return db


def _moment(db, video_id="111", ts="2026-11-29T23:30:00+00:00", title="Emiru x Emily day"):
    mid = db.insert_moment({"user_login": "emiru", "user_name": "Emiru", "video_id": video_id, "signal_ts": ts,
                            "stream_title": title, "status": "scored"})
    return db.get_moment(mid)


def test_dates_rule_uses_eastern_day():
    db = _db_with_campaign({"kind": "dates", "dates": ["2026-11-29"], "summary": "Nov 29 only"})
    # 03:30 UTC on Nov 30 is still Nov 29 evening in New York
    assert campaigns_for("emiru", db, moment=_moment(db, ts="2026-11-30T03:30:00+00:00"))
    assert not campaigns_for("emiru", db, moment=_moment(db, ts="2026-12-02T20:00:00+00:00"))
    assert campaigns_for("emiru", db)                  # without a moment: same as before (streamer-level)


def test_vod_recent_and_title_rules():
    info = {"video_id": "555", "title": "christmas subathon day 3", "days": {"2026-12-20"},
            "when": "2026-12-20T20:00:00+00:00"}
    assert stream_fits({"kind": "vods", "vod_ids": ["555"]}, info)
    assert not stream_fits({"kind": "vods", "vod_ids": ["556"]}, info)
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    assert stream_fits({"kind": "recent", "recent_days": 7}, info, now)
    assert not stream_fits({"kind": "recent", "recent_days": 1}, info, now)
    assert stream_fits({"kind": "any", "title_words": ["subathon"]}, info)
    assert not stream_fits({"kind": "any", "title_words": ["tournament"]}, info)
    assert stream_fits(None, info) and stream_fits({"kind": "unclear"}, info)
    assert stream_fits({"kind": "any", "from_date": "2026-12-20"}, info)
    assert not stream_fits({"kind": "any", "from_date": "2026-12-21"}, info)


def test_stream_start_day_counts_too():
    db = _db_with_campaign({"kind": "dates", "dates": ["2026-11-29"]})
    db.execute("INSERT INTO streams(stream_id, user_login, started_at) VALUES('s1','emiru','2026-11-29T22:00:00+00:00')")
    mid = db.insert_moment({"user_login": "emiru", "video_id": "9", "stream_id": "s1",
                            "signal_ts": "2026-11-30T07:00:00+00:00", "status": "scored"})   # past midnight
    assert stream_info(db, db.get_moment(mid))["days"] == {"2026-11-29", "2026-11-30"}


def test_rule_links_skip_socials_and_export_google_docs():
    d = ("twitch.tv/emiru https://www.youtube.com/@x RULES: https://reachclipping.com/Emiru. "
         "Doc: https://docs.google.com/document/d/AbC_1/edit")
    assert rule_links(d) == ["https://reachclipping.com/Emiru",
                             "https://docs.google.com/document/d/AbC_1/export?format=txt"]


class _FakeScorer:
    daily_budget = 0.5

    def __init__(self, kind="dates"):
        self.spent, self.calls = 0.0, []
        self.client = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))
        self.kind = kind

    def _parse(self, **kw):
        self.calls.append(kw)
        out = SimpleNamespace(model_dump=lambda: {"kind": self.kind, "dates": ["2026-11-29", "Nov 30"], "vod_ids": [],
                                                  "title_words": [], "recent_days": None, "summary": "Nov 29 only"})
        return SimpleNamespace(parsed_output=out, usage=SimpleNamespace(input_tokens=900, output_tokens=60))

    def spent_today(self):
        return self.spent

    def _add_spend(self, usd):
        self.spent += usd

    @staticmethod
    def cost(model, usage):
        return 0.0001


def test_refresh_reads_once_and_keeps_manual_rules():
    db = _db_with_campaign()
    http = SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no links to fetch")))
    sc = _FakeScorer()
    changed = refresh_rules(db, http, sc)
    rule = db.campaigns()[0]["stream_rule"]
    assert len(changed) == 1 and rule["dates"] == ["2026-11-29"] and rule["source"] == "auto"   # bad date dropped
    assert "November 29th" in sc.calls[0]["messages"][0]["content"]
    assert refresh_rules(db, http, sc) == [] and len(sc.calls) == 1        # same description: not read again
    db.set_stream_rule("c1", {"kind": "any", "source": "manual", "summary": "Any stream"})
    db.execute("UPDATE campaigns SET description='changed' WHERE id='c1'")
    assert refresh_rules(db, http, sc) == []                               # your rule wins
    assert describe(db.campaigns()[0]["stream_rule"]) == "Any stream"


def test_refresh_without_claude_does_nothing():
    db = _db_with_campaign()
    assert refresh_rules(db, None, None) == [] and db.campaigns()[0]["stream_rule"] is None


def test_dashboard_groups_and_manual_override():
    from fastapi.testclient import TestClient
    from clipbot.dashboard.app import create_app
    db = _db_with_campaign({"kind": "dates", "dates": ["2026-11-29"], "summary": "Nov 29 only", "source": "auto"})
    good, other = _moment(db), _moment(db, ts="2026-12-05T20:00:00+00:00")
    for m in (good, other):
        db.insert_clip({"moment_id": m["id"], "user_login": "emiru", "start_sec": 0, "end_sec": 30,
                        "layout": "centered", "status": "queued"})
    eng = SimpleNamespace(db=db, cfg=SimpleNamespace(raw={}), status={})
    client = TestClient(create_app(eng))
    rows = {r["moment_id"]: r for r in client.get("/api/clips").json()}
    assert rows[good["id"]]["campaign"]["streams"] == "Nov 29 only"
    assert rows[other["id"]]["campaign"] is None                          # wrong stream: "No campaign" tab
    r = client.post("/api/campaigns/c1/streams", json={"mode": "dates", "values": "2026-11-29, 2026-12-05"})
    assert r.status_code == 200 and "2026-12-05" in r.json()["streams"]
    rows = {r["moment_id"]: r for r in client.get("/api/clips").json()}
    assert rows[other["id"]]["campaign"]["rule_source"] == "manual"
    assert client.post("/api/campaigns/c1/streams", json={"mode": "dates", "values": "soon"}).status_code == 400
    assert client.post("/api/campaigns/c1/streams", json={"mode": "auto"}).status_code == 200
    assert db.campaigns()[0]["stream_rule"] is None


def test_year_guessed_wrong_is_fixed():
    from clipbot.campaign_rules import _fix_year
    assert _fix_year("2025-12-21", "2026-12-19") == "2026-12-21"
    assert _fix_year("2026-11-29", "2026-12-19") == "2026-11-29"        # a recent past date stays
    assert _fix_year("2026-01-03", "2026-12-28") == "2027-01-03"


def test_event_campaigns_need_their_vods():
    info = {"video_id": "555", "title": "jail time", "days": {"2026-12-22"}, "when": "2026-12-22T14:00:00+00:00"}
    assert not stream_fits({"kind": "event", "vod_ids": []}, info)          # regular streams don't count
    assert stream_fits({"kind": "event", "vod_ids": ["555"]}, info)
    assert "Change" in describe({"kind": "event", "summary": "Tfue Tournament only"})


def test_focus_flag_and_posting_pace():
    from datetime import timedelta
    from fastapi.testclient import TestClient
    from clipbot.dashboard.app import create_app
    from clipbot.db import iso, utcnow
    db = _db_with_campaign()
    m = _moment(db)
    j = db.insert_moment({"user_login": "jynxzi", "user_name": "Jynxzi", "signal_ts": iso(), "status": "scored"})
    for mid, login in ((m["id"], "emiru"), (j, "jynxzi")):
        db.insert_clip({"moment_id": mid, "user_login": login, "start_sec": 0, "end_sec": 20, "layout": "centered",
                        "status": "done"})
    eng = SimpleNamespace(db=db, cfg=SimpleNamespace(raw={"clipper": {"focus_streamers": ["jynxzi", "kaicenat"]},
                                                          "poster": {"min_gap_minutes": 120}}), status={})
    client = TestClient(create_app(eng))
    focus = {r["streamer"]: r["focus"] for r in client.get("/api/clips").json()}
    assert focus == {"Jynxzi": True, "Emiru": False}
    assert client.get("/api/posting").json()["minutes_since"] is None
    db.insert_post({"clip_id": 1, "platform": "tiktok", "status": "manual", "sent_at": iso(utcnow() - timedelta(minutes=45))})
    p = client.get("/api/posting").json()
    assert p["minutes_since"] == 45 and p["wait_minutes"] == 75 and p["posts_last_24h"] == 1
