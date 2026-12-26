"""Which stream(s) a campaign pays for.

Some campaigns only accept clips from one stream ("Content must be sourced from Emiru's stream on November
29th", "recent streams only"). ClipBot reads the campaign's public description plus any public rules page
it links to (robots.txt respected, no logins), asks Claude Haiku what the eligible streams are, and stores
the answer on the campaign as `stream_rule`:

    {"kind": "any" | "dates" | "vods" | "recent" | "unclear",
     "dates": ["2026-11-29"],        # stream days (US Eastern) that count
     "vod_ids": ["2961604334"],      # Twitch VOD ids that count
     "title_words": ["christmas"],   # words the stream title must contain (all of them)
     "recent_days": 7,               # "recent streams only"
     "summary": "Emiru's stream on Nov 29 only",
     "source": "auto" | "manual", "desc_hash": "...", "checked_at": "..."}

A clip belongs to a campaign only if the streamer is linked AND the clip's stream fits the rule. A rule you
set by hand (source=manual) is never overwritten. "unclear" counts like "any" (ClipBot couldn't tell, so it
doesn't hide clips), but the dashboard says so, so you can check the brief.
"""
from __future__ import annotations

import hashlib
import html as _html
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from clipbot.db import DB, iso

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
MODEL = "claude-haiku-5-5"
MAX_PER_RUN = 8
_URL_RE = re.compile(r"https?://[^\s)<>\"']+|(?:www\.)?[a-z0-9-]+\.[a-z]{2,}/[^\s)<>\"']+", re.I)
_SOCIAL = ("twitch.tv", "youtube.com", "youtu.be", "tiktok.com", "instagram.com", "kick.com", "x.com",
           "twitter.com", "discord.gg", "discord.com", "linktr.ee")
_VOD_RE = re.compile(r"twitch\.tv/videos/(\d+)", re.I)


class StreamRule(BaseModel):
    kind: str = Field(description="'any' = every stream of the streamer counts; 'dates' = only streams on "
                                  "specific days; 'vods' = only specific Twitch VODs; 'recent' = only recent streams; "
                                  "'event' = only content from a specific event, show, podcast episode, video, "
                                  "tournament or provided footage (NOT the streamer's normal streams); "
                                  "'unclear' = the text mentions a stream limit but you can't tell which")
    dates: list[str] = Field(default_factory=list, description="eligible stream days as YYYY-MM-DD")
    vod_ids: list[str] = Field(default_factory=list, description="eligible Twitch VOD ids (digits only)")
    title_words: list[str] = Field(default_factory=list,
                                   description="ONLY when the rules identify the eligible stream by words in its Twitch "
                                               "title (e.g. 'only the stream titled ... SUBATHON'). Never for games, "
                                               "game modes or content types. Usually empty; lowercase")
    from_date: str | None = Field(default=None, description="streams ON OR AFTER this day count (YYYY-MM-DD), when "
                                                         "the rules say 'from <date> onward' / 'starting <date>'")
    recent_days: int | None = Field(default=None, description="for 'recent': how many days back still count")
    summary: str = Field(description="one short line for the dashboard, e.g. \"Emiru's Nov 29 stream only\"")


SYSTEM = """You read clipping-campaign briefs and say which livestreams a clip may come from. Answer only from \
the text. Most campaigns accept any stream of the streamer: then kind='any'. Use 'dates' / 'vods' / 'recent' only \
when the text clearly limits it. Resolve dates without a year using the campaign's date given in the message. \
If the content must come from a particular event, tournament, podcast, episode, video or provided folder, that is 'event' even if a streamer is named: their regular streams do not count. Ignore rules about editing, hashtags, captions, posting or payment."""


def _clean_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", _html.unescape(text)).strip()


def rule_links(description: str) -> list[str]:
    """Public rules/brief pages linked from the description (not the streamer's social profiles)."""
    out = []
    for u in _URL_RE.findall(description or ""):
        u = u.rstrip(".,;")
        if not u.lower().startswith("http"):
            u = "https://" + u
        host = re.sub(r"^https?://(www\.)?", "", u.lower()).split("/")[0]
        if any(host == s or host.endswith("." + s) for s in _SOCIAL):
            continue
        m = re.match(r"https://docs\.google\.com/document/d/([\w-]+)", u)
        if m:                                       # a public Google Doc: its plain-text export
            u = f"https://docs.google.com/document/d/{m.group(1)}/export?format=txt"
        if u not in out:
            out.append(u)
    return out[:2]


def fetch_rules_text(http, description: str) -> str:
    """Text of the public rules pages (robots.txt respected). Missing pages are just skipped."""
    parts = []
    for u in rule_links(description):
        try:
            r = http.get(u, check_robots=True, min_gap=3, follow_redirects=True, timeout=20)
        except Exception as e:                      # robots disallow, network, ...
            log.info("Rules page %s not read: %s", u, e)
            continue
        if r.status_code == 200:
            parts.append(f"[{u}]\n" + _clean_html(r.text)[:6000])
    return "\n\n".join(parts)


def desc_hash(description: str) -> str:
    return hashlib.sha1((description or "").encode("utf-8")).hexdigest()[:12]


def extract_rule(scorer, campaign: dict, rules_text: str) -> dict | None:
    """Ask Claude Haiku (counts toward the daily Claude budget). None if Claude isn't available."""
    if scorer is None or getattr(scorer, "client", None) is None or scorer.spent_today() >= scorer.daily_budget:
        return None
    seen = campaign.get("first_seen") or iso()
    prompt = (f"Campaign: {campaign.get('name')}\nFirst seen: {seen[:10]}\n"
              f"Streamers it's linked to: {', '.join(campaign.get('linked_streamers') or []) or 'unknown'}\n\n"
              f"Description:\n{campaign.get('description') or ''}\n\n"
              f"Linked rules pages:\n{rules_text or '(none readable)'}")
    try:
        resp = scorer.client.messages.parse(model=MODEL, max_tokens=1500, system=SYSTEM, output_format=StreamRule,
                                            messages=[{"role": "user", "content": prompt}],
                                            output_config={"effort": "low"})
    except Exception as e:
        log.warning("Stream rule for %s failed: %s", campaign.get("name"), e)
        return None
    scorer._add_spend(scorer.cost(MODEL, resp.usage))
    v = resp.parsed_output
    if v is None:
        return None
    rule = v.model_dump()
    rule["dates"] = [d for d in rule["dates"] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    rule["vod_ids"] = [x for x in rule["vod_ids"] if x.isdigit()] + \
        [x for x in _VOD_RE.findall((campaign.get("description") or "") + rules_text) if x not in rule["vod_ids"]]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", rule.get("from_date") or ""):
        rule["from_date"] = None
    # briefs say "December 21st" without a year; a date far before the campaign appeared means the year was guessed wrong
    rule["dates"] = sorted({_fix_year(d, seen[:10]) for d in rule["dates"]})
    rule["from_date"] = _fix_year(rule["from_date"], seen[:10]) if rule["from_date"] else None
    summary = re.sub(r"<[^>]*>", "", rule.get("summary") or "")
    summary = re.split(r"""['"]\s*,\s*['"]?\w+['"]?\s*:""", summary)[0]     # stray JSON the model leaked in
    rule["summary"] = summary.strip()[:160]
    rule["title_words"] = [w.lower() for w in rule["title_words"] if w.strip()][:4]
    if rule["kind"] in ("dates", "vods"):           # the day / VOD already pins the stream
        rule["title_words"] = []
    if rule["kind"] == "event" and rule["dates"] and not rule["vod_ids"]:
        rule["kind"] = "dates"                       # "his Dec 18 stream": the day pins it, any stream that day
    if rule["kind"] == "dates" and not rule["dates"]:
        rule["kind"] = "unclear"
    if rule["kind"] == "vods" and not rule["vod_ids"]:
        rule["kind"] = "unclear"
    if rule["kind"] not in ("any", "dates", "vods", "recent", "event", "unclear"):
        rule["kind"] = "unclear"
    return rule


def _fix_year(day: str, seen: str) -> str:
    """Move a date forward a year at a time while it's more than ~10 months before the campaign was first seen."""
    try:
        d, s = datetime.fromisoformat(day).date(), datetime.fromisoformat(seen).date()
    except ValueError:
        return day
    while (s - d).days > 300:
        try:
            d = d.replace(year=d.year + 1)
        except ValueError:                           # Feb 29
            break
    return d.isoformat()


def refresh_rules(db: DB, http, scorer, limit: int = MAX_PER_RUN) -> list[dict]:
    """Read the stream rule of active campaigns linked to a streamer that are new or whose description changed.
    Returns the campaigns whose rule changed."""
    changed = []
    for c in db.campaigns():
        if c["status"] not in ("active", "low_budget") or not (c["linked_streamers"] or c.get("matched")):
            continue
        old = c.get("stream_rule") or {}
        if old.get("source") == "manual" or old.get("desc_hash") == desc_hash(c.get("description") or ""):
            continue
        if len(changed) >= limit:
            break
        rule = extract_rule(scorer, c, fetch_rules_text(http, c.get("description") or ""))
        if rule is None:
            break                                  # no Claude / out of budget: try again next scan
        rule.update(source="auto", desc_hash=desc_hash(c.get("description") or ""), checked_at=iso())
        db.set_stream_rule(c["id"], rule)
        log.info("Campaign %s: streams that count: %s", c["name"], rule["summary"])
        changed.append({**c, "stream_rule": rule})
    return changed


def _et_day(ts: str | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET).date().isoformat()
    except ValueError:
        return None


def stream_info(db: DB, moment: dict) -> dict:
    """The facts a rule is checked against: VOD id, stream title and the stream's days (start + moment)."""
    started = None
    if moment.get("stream_id"):
        rows = db.query("SELECT started_at FROM streams WHERE stream_id=?", (moment["stream_id"],))
        started = rows[0]["started_at"] if rows else None
    days = {d for d in (_et_day(started), _et_day(moment.get("signal_ts"))) if d}
    return {"video_id": str(moment.get("video_id") or ""), "title": (moment.get("stream_title") or "").lower(),
            "days": days, "when": moment.get("signal_ts") or started}


def stream_fits(rule: dict | None, info: dict, now: datetime | None = None) -> bool:
    """Does a stream (from stream_info) fit a campaign's rule? No rule / 'any' / 'unclear' = yes."""
    if not rule:
        return True
    words = rule.get("title_words") or []           # "the Christmas subathon": the stream title must say so
    if words and not all(w in info["title"] for w in words):
        return False
    start = rule.get("from_date")                    # "from Dec 20 onward"
    if start and not any(d >= start for d in info["days"]):
        return False
    kind = rule.get("kind")
    if kind in (None, "any", "unclear"):
        return True
    if kind == "vods":
        return info["video_id"] in set(rule.get("vod_ids") or [])
    if kind == "event":           # specific event/podcast/video: ClipBot can't tell which streams; only VODs you set
        return bool(rule.get("vod_ids")) and info["video_id"] in set(rule["vod_ids"])
    if kind == "dates":
        return bool(info["days"] & set(rule.get("dates") or []))
    if kind == "recent":
        days = int(rule.get("recent_days") or 7)
        try:
            when = datetime.fromisoformat((info["when"] or "").replace("Z", "+00:00"))
        except ValueError:
            return False
        return (now or datetime.now(timezone.utc)) - when <= timedelta(days=days)
    return True


def describe(rule: dict | None) -> str:
    if not rule:
        return "Not checked yet"
    if rule.get("kind") == "event" and not rule.get("vod_ids"):
        return (rule.get("summary") or "A specific event only") + " (add its VODs with Change)"
    if rule.get("kind") == "unclear":
        return (rule.get("summary") or "Stream limit unclear") + " (check the brief)"
    return rule.get("summary") or ("Any stream" if rule.get("kind") == "any" else rule.get("kind", ""))
