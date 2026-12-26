from datetime import date, datetime

from clipbot.obsidian.writer import (cell, daily_note_relpath, render_campaign_tracker, render_daily,
                                     render_live_now, write_note)
from clipbot.scanner.content_rewards import parse_campaigns

NOW = datetime(2026, 12, 2, 14, 30)


def campaign(**kw):
    base = dict(id="c1", name="Kai Cenat Clipping", brand="Brand", category="Streamer", type="cpm",
                rate_per_1k=1.5, cap_per_clip=100.0, budget_total=10_000, budget_remaining=5_000,
                platforms=["tiktok", "instagram"], requires_application=0, description="Clip Kai.",
                url="https://contentrewards.com/c/campaigns/c1", status="active", matched=1,
                match_reason="watchlist: kaicenat", linked_streamers=[], score=50.0)
    base.update(kw)
    return base


def stream(**kw):
    base = dict(stream_id="s1", user_login="kaicenat", user_name="KaiCenat", title="NBA watch party",
                category="Just Chatting", viewers=50_000, peak_viewers=60_000, is_watchlist=1,
                is_sports_reaction=1, sports_relevance=0.7, restream_risk=0, campaign_id=None,
                score=40.0, peak_score=45.0)
    base.update(kw)
    return base


# ---------------------------------------------------------------- helpers
def test_cell_escapes_pipes_and_newlines():
    assert cell("a|b\nc") == "a\\|b c"
    assert cell(None) == ""
    assert cell("x" * 100, 10).endswith("…") and len(cell("x" * 100, 10)) == 10


def test_daily_note_path():
    assert daily_note_relpath(date(2026, 12, 2)) == "Daily/2026-12-02.md"


# ---------------------------------------------------------------- Campaign Tracker
def test_tracker_sorted_by_score_and_hides_unlisted():
    md = render_campaign_tracker([
        campaign(id="low", name="Low One", score=10),
        campaign(id="high", name="High One", score=90),
        campaign(id="gone", name="Gone One", score=99, status="not_listed"),
    ], NOW)
    assert md.index("High One") < md.index("Low One")
    assert "Gone One" not in md
    assert "**2** listed campaigns" in md


def test_tracker_includes_rules_for_matched_only():
    md = render_campaign_tracker([
        campaign(id="m", name="Matched Camp", description="Use #kaicenat"),
        campaign(id="u", name="Music Thing", matched=0, match_reason=""),
    ], NOW)
    rules = md.split("## Rules & details")[1]
    assert "Matched Camp" in rules and "Use #kaicenat" in rules
    assert "Music Thing" not in rules


def test_tracker_pipe_in_name_does_not_break_table():
    md = render_campaign_tracker([campaign(name="GTA | Lucia")], NOW)
    row = [l for l in md.splitlines() if "GTA" in l and l.startswith("|")][0]
    assert "GTA \\| Lucia" in row
    assert row.count(" | ") == 8           # 9 columns


def test_low_budget_and_pool_rendering():
    md = render_campaign_tracker([campaign(status="low_budget", budget_remaining=500),
                                  campaign(id="p", name="Pool", type="pool", rate_per_1k=None)], NOW)
    assert "⚠️" in md and "| pool |" in md


# ---------------------------------------------------------------- Live Now
def test_live_now_labels_and_offline():
    md = render_live_now([stream(), stream(stream_id="s2", user_login="bob", user_name="Bob",
                                           is_watchlist=0, restream_risk=1, is_sports_reaction=0, score=5)],
                         ["kaicenat", "jynxzi"], NOW)
    assert "🏀 sports reaction" in md and "no paid campaign" in md
    assert "possible restream" in md
    assert "**Watchlist offline:** jynxzi" in md
    assert md.index("KaiCenat") < md.index("Bob")          # sorted by score


def test_live_now_shows_campaign_name():
    md = render_live_now([stream(campaign_id="c1")], ["kaicenat"], NOW, {"c1": "Kai Campaign"})
    assert "💰 campaign" in md and "Kai Campaign" in md


def test_live_now_empty():
    assert "Nobody on your watchlist" in render_live_now([], ["kaicenat"], NOW)


# ---------------------------------------------------------------- Daily
def test_daily_note_sections():
    md = render_daily(date(2026, 12, 2), [stream()], [campaign()], [campaign()],
                      [{"sent_at": "2026-12-02T18:05:00+00:00", "kind": "live", "title": "Kai is live"}], NOW)
    for heading in ("Best stream opportunities", "Top campaigns", "New campaigns today", "Alerts sent today"):
        assert heading in md
    assert "Wednesday, December 02, 2026" in md
    assert "18:05 UTC" in md


def test_daily_caps_new_campaigns():
    many = [campaign(id=str(i), name=f"C{i}") for i in range(30)]
    md = render_daily(date(2026, 12, 2), [], [], many, [], NOW)
    assert "…and 5 more" in md


# ---------------------------------------------------------------- write_note
def test_write_note_creates_and_skips_unchanged(tmp_path):
    md = render_live_now([stream()], ["kaicenat"], NOW)
    assert write_note(tmp_path, "Live Now.md", md) is True
    # same content, different timestamp -> not rewritten
    md2 = render_live_now([stream()], ["kaicenat"], datetime(2026, 12, 2, 15, 0))
    assert write_note(tmp_path, "Live Now.md", md2) is False
    md3 = render_live_now([stream(viewers=70_000)], ["kaicenat"], NOW)
    assert write_note(tmp_path, "Live Now.md", md3) is True
    assert "70,000" in (tmp_path / "Live Now.md").read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp"))


def test_write_note_makes_subfolders(tmp_path):
    write_note(tmp_path, "Daily/2026-12-02.md", "# hi\n")
    assert (tmp_path / "Daily" / "2026-12-02.md").read_text(encoding="utf-8") == "# hi\n"


# ---------------------------------------------------------------- scanner parser (fixture)
def test_content_rewards_parser_on_synthetic_page():
    import json
    data = {"campaigns": [{"id": "abc", "title": "$$5,000 Emiru Clipping", "brand": "Reach",
                           "category": "Streamer", "type": "cpm", "payoutSortRaw": 2, "maxPayoutCents": 15000,
                           "budgetTotalRaw": 7500, "availableBudgetRaw": 7000, "platforms": ["tiktok"],
                           "requiresApplication": False, "description": "Clip Emiru — best moments"}]}
    chunk = json.dumps("1:" + json.dumps(data))[1:-1]
    html = f'<script>self.__next_f.push([1,"{chunk}"])</script>'
    [c] = parse_campaigns(html)
    assert c.name == "$5,000 Emiru Clipping"
    assert c.rate_per_1k == 2 and c.cap_per_clip == 150 and c.budget_remaining == 7000
    assert c.url.endswith("/c/campaigns/abc")
    assert "—" in c.description

def test_campaign_page_status_parser():
    import json
    from clipbot.scanner.content_rewards import parse_campaign_page
    def page(obj):
        chunk = json.dumps("1:" + json.dumps(obj))[1:-1]
        return f'<script>self.__next_f.push([1,"{chunk}"])</script>'
    active = page({"q": {"status": "success"}, "c": {"status": "active", "budget": 2500000, "metrics": {"budgetSpentCents": 50000}}})
    assert parse_campaign_page(active) == {"status": "active", "budget_total": 25000.0, "budget_remaining": 24500.0}
    assert parse_campaign_page(page({"c": {"status": "ended"}}))["status"] == "ended"
    assert parse_campaign_page(page({"q": {"status": "success"}})) is None
