"""Captions, hashtags and earnings math for posting. Pure functions (easy to test)."""
from __future__ import annotations

import re

HASHTAG = re.compile(r"(?<![\w#])#([A-Za-z0-9_]{2,50})")


def extract_hashtags(text: str) -> list[str]:
    """Hashtags written in a campaign's public description, in order, de-duplicated."""
    seen, out = set(), []
    for tag in HASHTAG.findall(text or ""):
        if tag.lower() not in seen:
            seen.add(tag.lower())
            out.append("#" + tag)
    return out


def normalize_tags(text_or_list) -> list[str]:
    items = text_or_list if isinstance(text_or_list, list) else re.split(r"[\s,]+", text_or_list or "")
    seen, out = set(), []
    for t in items:
        t = t.strip()
        if not t:
            continue
        t = "#" + t.lstrip("#")
        if re.fullmatch(r"#[A-Za-z0-9_]{2,50}", t) and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def streamer_tag(name: str) -> str:
    return "#" + re.sub(r"[^A-Za-z0-9_]", "", name or "").lower()


def default_hashtags(streamer_name: str, sports: bool, required: list[str], defaults: list[str],
                     limit: int = 8) -> list[str]:
    """Required campaign tags first (never dropped), then the streamer, then your defaults."""
    tags = normalize_tags(required)
    extra = normalize_tags([streamer_tag(streamer_name)] + (["#sports"] if sports else []) + list(defaults))
    for t in extra:
        if len(tags) >= max(limit, len(normalize_tags(required))):
            break
        if t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
    return tags


def build_caption(text: str, hashtags: list[str], max_len: int = 2200) -> str:
    body = (text or "").strip()
    tags = " ".join(hashtags)
    caption = f"{body}\n\n{tags}".strip() if tags else body
    return caption[:max_len]


def youtube_title(text: str, max_len: int = 100) -> str:
    """YouTube titles max 100 chars; '#Shorts' added (YouTube's own docs don't require it, but it's harmless)."""
    base = re.sub(r"\s+", " ", (text or "Clip").strip())
    suffix = " #Shorts"
    return (base[: max_len - len(suffix)].rstrip() + suffix) if "#shorts" not in base.lower() else base[:max_len]


def missing_required(caption: str, required: list[str]) -> list[str]:
    have = {t.lower() for t in HASHTAG.findall(caption or "")}
    return [t for t in normalize_tags(required) if t[1:].lower() not in have]


def engagement_rate(views: int | None, likes: int | None, comments: int | None, shares: int | None) -> float | None:
    """(likes + comments + shares) / views, as a %. None if views or all counts are unknown."""
    if not views or (likes is None and comments is None and shares is None):
        return None
    return round(100 * ((likes or 0) + (comments or 0) + (shares or 0)) / views, 1)


# ---------------------------------------------------------------- earnings
def post_earnings(views: int | None, rate_per_1k: float | None, cap_per_post: float | None,
                  platform_fee: float = 0.10) -> tuple[float, float]:
    """(gross, net) for one post: views/1000 x rate, capped per post, minus the platform fee."""
    if not views or not rate_per_1k:
        return 0.0, 0.0
    gross = views / 1000 * rate_per_1k
    if cap_per_post:
        gross = min(gross, cap_per_post)
    return round(gross, 2), round(gross * (1 - platform_fee), 2)
