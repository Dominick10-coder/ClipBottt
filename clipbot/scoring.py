"""Opportunity scoring. Pure functions, no I/O, so they're easy to test.

Stream score (0-100)   = 100 x money x viewers x sports
  money   : no campaign -> no_campaign_factor (labelled "no paid campaign", never hidden)
            campaign    -> no_campaign_factor + (1 - no_campaign_factor) x rate x budget_left
            so a stream with a campaign never scores below the same stream without one.
  viewers : log scale, 100k viewers (viewers_ref) = 1.0, 10k = 0.8, 1k = 0.6
  sports  : (1 + bonus x relevance) / (1 + bonus) -> sports reaction 1.0, unrelated 0.5

Campaign score (0-100) = 100 x rate x budget x cap x match
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class ScoringWeights:
    no_campaign_factor: float = 0.25
    rate_ref: float = 3.0
    cap_ref: float = 100.0
    viewers_ref: int = 100_000
    sports_bonus: float = 1.0
    unmatched_campaign_factor: float = 0.5
    pool_rate_equivalent: float = 1.0


@dataclass(frozen=True)
class CampaignTerms:
    rate_per_1k: float | None
    budget_total: float | None
    budget_remaining: float | None
    cap_per_clip: float | None = None
    is_pool: bool = False


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def budget_left_ratio(total: float | None, remaining: float | None) -> float:
    if not total or total <= 0 or remaining is None:
        return 0.0
    return clamp(remaining / total)


def effective_rate(terms: CampaignTerms, w: ScoringWeights) -> float:
    if terms.is_pool:
        return w.pool_rate_equivalent
    return terms.rate_per_1k or 0.0


def rate_factor(rate: float | None, w: ScoringWeights) -> float:
    if not rate or rate <= 0:
        return 0.0
    return clamp(rate / w.rate_ref)


def money_factor(terms: CampaignTerms | None, w: ScoringWeights) -> float:
    if terms is None:
        return w.no_campaign_factor
    paid = rate_factor(effective_rate(terms, w), w) * budget_left_ratio(
        terms.budget_total, terms.budget_remaining)
    return w.no_campaign_factor + (1 - w.no_campaign_factor) * paid


def viewers_factor(viewers: int | None, w: ScoringWeights) -> float:
    if not viewers or viewers <= 1:
        return 0.0
    return clamp(math.log10(viewers) / math.log10(w.viewers_ref))


def sports_factor(relevance: float, w: ScoringWeights) -> float:
    return (1 + w.sports_bonus * clamp(relevance)) / (1 + w.sports_bonus)


def score_stream(viewers: int, sports_relevance: float, campaign: CampaignTerms | None,
                 w: ScoringWeights) -> float:
    s = 100 * money_factor(campaign, w) * viewers_factor(viewers, w) * sports_factor(sports_relevance, w)
    return round(s, 1)


def moment_signal_score(chat_ratio: float | None, clip_views: int | None,
                        loudness_spike_db: float | None, sports: bool = False) -> float:
    """How strong a moment looks from raw signals alone (0-100), before Claude sees it.

    Each signal becomes 0..1, then they're combined like independent chances ("any strong signal is
    enough, several together are better"): 1 - (1-chat)(1-clip)(1-0.6*loud).
      chat : message rate vs baseline; 6x baseline = 1.0
      clip : Twitch clip views on a log scale; 1,000 views = 1.0
      loud : loudness jump in dB; 15 dB = 1.0 (weighted lower: yelling also happens in ads/music)
    Sports reactions get a 10% boost.
    """
    chat = clamp((chat_ratio - 1) / 5) if chat_ratio and chat_ratio > 1 else 0.0
    clip = clamp(math.log10(clip_views + 1) / 3) if clip_views else 0.0
    loud = clamp(loudness_spike_db / 15) if loudness_spike_db and loudness_spike_db > 0 else 0.0
    strength = 1 - (1 - chat) * (1 - clip) * (1 - 0.6 * loud)
    if sports:
        strength = min(1.0, strength * 1.1)
    return round(100 * strength, 1)


def score_campaign(terms: CampaignTerms, matched: bool, w: ScoringWeights) -> float:
    ratio = budget_left_ratio(terms.budget_total, terms.budget_remaining)
    if ratio <= 0:
        return 0.0
    budget = 0.3 + 0.7 * ratio
    cap = 1.0 if terms.cap_per_clip is None else clamp(terms.cap_per_clip / w.cap_ref, 0.3, 1.0)
    match = 1.0 if matched else w.unmatched_campaign_factor
    return round(100 * rate_factor(effective_rate(terms, w), w) * budget * cap * match, 1)
