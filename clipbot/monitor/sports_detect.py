"""Decides whether a stream is sports-related, a sports *reaction*, or a likely pirated restream."""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class SportsRules:
    sports_keywords: list[str] = field(default_factory=list)
    reaction_keywords: list[str] = field(default_factory=list)
    restream_red_flags: list[str] = field(default_factory=list)
    sports_categories: list[str] = field(default_factory=list)
    reaction_categories: list[str] = field(default_factory=list)


@dataclass
class SportsAssessment:
    relevance: float               # 0..1
    is_sports_reaction: bool
    restream_risk: bool            # looks like a TV/league broadcast restream: never alert, never clip
    reasons: list[str]


def find_keywords(text: str, keywords: list[str]) -> list[str]:
    """Whole-word, case-insensitive. A keyword may be followed by digits ("2k" matches "2K26")."""
    t = text.lower()
    hits = []
    for kw in keywords:
        k = str(kw).lower().strip()
        if k and re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z])", t):
            hits.append(k)
    return hits


def assess(title: str, category: str, rules: SportsRules) -> SportsAssessment:
    title = title or ""
    category = category or ""
    cat = category.lower()
    sports_cats = {c.lower() for c in rules.sports_categories}
    reaction_cats = {c.lower() for c in rules.reaction_categories}

    sports_hits = find_keywords(title, rules.sports_keywords)
    reaction_hits = find_keywords(title, rules.reaction_keywords)
    red_flags = find_keywords(title, rules.restream_red_flags)
    in_sports_cat = cat in sports_cats

    reasons: list[str] = []
    relevance = 0.0
    if in_sports_cat:
        relevance += 0.5
        reasons.append(f"category: {category}")
    if sports_hits:
        relevance += 0.4
        reasons.append("title: " + ", ".join(sports_hits[:4]))
    if reaction_hits and (sports_hits or in_sports_cat):
        relevance += 0.3
        reasons.append("reaction: " + ", ".join(reaction_hits[:3]))
    relevance = min(1.0, relevance)

    is_reaction = bool(sports_hits) and (bool(reaction_hits) or cat in reaction_cats or cat == "sports")

    # Twitch's "Sports" category is where TV broadcasts get pirated. A Sports-category stream whose
    # title names a league/sport but has no reaction keyword is treated as a possible restream.
    # Red-flag words always mean restream risk.
    restream = bool(red_flags) or (cat == "sports" and bool(sports_hits) and not reaction_hits)
    if restream:
        reasons.append("possible restream" + (f" ({', '.join(red_flags)})" if red_flags else ""))
        is_reaction = False

    return SportsAssessment(relevance=relevance, is_sports_reaction=is_reaction,
                            restream_risk=restream, reasons=reasons)
