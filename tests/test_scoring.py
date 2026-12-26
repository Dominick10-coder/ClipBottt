import pytest

from clipbot.monitor.sports_detect import SportsRules, assess, find_keywords
from clipbot.scoring import (CampaignTerms, ScoringWeights, budget_left_ratio, money_factor,
                             score_campaign, score_stream, sports_factor, viewers_factor)

W = ScoringWeights()
GOOD = CampaignTerms(rate_per_1k=2.0, budget_total=10_000, budget_remaining=8_000, cap_per_clip=100)


# ---------------------------------------------------------------- building blocks
def test_budget_ratio_edges():
    assert budget_left_ratio(1000, 250) == 0.25
    assert budget_left_ratio(0, 100) == 0.0          # no total -> unknown -> 0
    assert budget_left_ratio(None, 100) == 0.0
    assert budget_left_ratio(1000, None) == 0.0
    assert budget_left_ratio(1000, 2000) == 1.0      # clamped
    assert budget_left_ratio(1000, -5) == 0.0


def test_viewers_factor_log_scale():
    assert viewers_factor(0, W) == 0
    assert viewers_factor(100_000, W) == pytest.approx(1.0)
    assert viewers_factor(10_000, W) == pytest.approx(0.8)
    assert viewers_factor(1_000_000, W) == 1.0       # clamped
    assert viewers_factor(1_000, W) < viewers_factor(10_000, W)


def test_sports_factor_range():
    assert sports_factor(1.0, W) == 1.0
    assert sports_factor(0.0, W) == 0.5
    assert sports_factor(5.0, W) == 1.0              # clamped


# ---------------------------------------------------------------- stream score
def test_no_campaign_is_labelled_not_hidden():
    s = score_stream(50_000, 1.0, None, W)
    assert s > 0                                      # still shows up
    assert money_factor(None, W) == W.no_campaign_factor


def test_campaign_never_scores_below_no_campaign():
    dead = CampaignTerms(rate_per_1k=0.1, budget_total=1000, budget_remaining=1)
    for c in (GOOD, dead):
        assert score_stream(30_000, 0.5, c, W) >= score_stream(30_000, 0.5, None, W)


def test_stream_score_monotonic():
    base = score_stream(10_000, 0.5, GOOD, W)
    assert score_stream(50_000, 0.5, GOOD, W) > base                     # more viewers
    assert score_stream(10_000, 1.0, GOOD, W) > base                     # more sports
    richer = CampaignTerms(3.0, 10_000, 8_000, 100)
    assert score_stream(10_000, 0.5, richer, W) > base                   # higher rate
    emptier = CampaignTerms(2.0, 10_000, 1_000, 100)
    assert score_stream(10_000, 0.5, emptier, W) < base                  # less budget


def test_stream_score_bounds():
    best = CampaignTerms(10.0, 1000, 1000)
    assert score_stream(10_000_000, 1.0, best, W) == 100.0
    assert score_stream(0, 1.0, best, W) == 0.0


# ---------------------------------------------------------------- campaign score
def test_campaign_score_exhausted_is_zero():
    assert score_campaign(CampaignTerms(3.0, 1000, 0), True, W) == 0.0


def test_campaign_score_match_and_cap():
    matched = score_campaign(GOOD, True, W)
    assert score_campaign(GOOD, False, W) == pytest.approx(matched * W.unmatched_campaign_factor, abs=0.1)
    low_cap = CampaignTerms(2.0, 10_000, 8_000, cap_per_clip=10)
    assert score_campaign(low_cap, True, W) < matched
    no_cap = CampaignTerms(2.0, 10_000, 8_000, cap_per_clip=None)
    assert score_campaign(no_cap, True, W) == matched                    # no cap = no penalty


def test_pool_campaign_uses_equivalent_rate():
    pool = CampaignTerms(None, 9000, 9000, is_pool=True)
    assert score_campaign(pool, True, W) > 0


# ---------------------------------------------------------------- sports detection
RULES = SportsRules(
    sports_keywords=["nba", "nfl", "2k", "game 7", "madden"],
    reaction_keywords=["watch party", "react", "reacts", "reacting"],
    restream_red_flags=["full game", "free stream"],
    sports_categories=["Sports", "NBA 2K26"],
    reaction_categories=["Just Chatting"],
)


def test_keywords_whole_word():
    assert find_keywords("NBA 2K26 grind", ["2k"]) == ["2k"]
    assert find_keywords("watching the knba draft", ["nba"]) == []
    assert find_keywords("NBA2K", ["nba"]) == ["nba"]


def test_watch_party_in_just_chatting_is_sports_reaction():
    a = assess("NFL WATCH PARTY 🏈 Chiefs vs Bills", "Just Chatting", RULES)
    assert a.is_sports_reaction and not a.restream_risk
    assert a.relevance == pytest.approx(0.7)


def test_sports_category_without_reaction_is_restream_risk():
    a = assess("NBA: Lakers vs Celtics LIVE", "Sports", RULES)
    assert a.restream_risk and not a.is_sports_reaction


def test_sports_category_non_league_stream_is_not_restream():
    a = assess("WEMBY WEDNESDAY card breaks w/ Grant", "Sports", RULES)
    assert not a.restream_risk


def test_sports_category_watch_party_is_reaction():
    a = assess("NFL watch party", "Sports", RULES)
    assert a.is_sports_reaction and not a.restream_risk


def test_red_flag_title_is_restream_risk():
    a = assess("NBA FULL GAME free stream", "Just Chatting", RULES)
    assert a.restream_risk and not a.is_sports_reaction


def test_non_sports_stream_has_zero_relevance():
    a = assess("chill stream, minecraft later", "Just Chatting", RULES)
    assert a.relevance == 0 and not a.is_sports_reaction and not a.restream_risk


def test_playing_2k_is_sports_but_not_a_reaction():
    a = assess("2K grind to 99", "NBA 2K26", RULES)
    assert a.relevance > 0.5 and not a.is_sports_reaction

def test_prompt_includes_pronouns():
    from clipbot.moments.scorer import build_prompt
    p = build_prompt({"user_name": "Lacy"}, "hi", None, "he/him")
    assert "pronouns: he/him" in p.splitlines()[0]
    assert "pronouns" not in build_prompt({"user_name": "X"}, "hi", None)
