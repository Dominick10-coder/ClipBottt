"""Content Rewards Discover scanner.

How it works (checked 2026-12-02):
- robots.txt allows /c/discover and /c/campaigns/*, but DISALLOWS /api/. So we only read the public
  Discover HTML page, never their API. That means we see the campaigns the page embeds on first load
  (~80-90), not the ones behind "load more".
- The page is a Next.js app; campaign data is embedded as JSON inside `self.__next_f.push(...)` scripts.
- Only a ~250 character description is public. The full campaign brief/rules need a login, so we store
  the description and link to the campaign page.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from clipbot.http import HttpClient
from clipbot.scanner.base import Campaign, CampaignScanner, ScannerError

log = logging.getLogger(__name__)

DISCOVER_URL = "https://contentrewards.com/c/discover"
CAMPAIGN_URL = "https://contentrewards.com/c/campaigns/{id}"
_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', re.S)
_LIST_RE = re.compile(r'\{\s*"campaigns"\s*:\s*\[')


def extract_payload(html: str) -> str:
    chunks = _CHUNK_RE.findall(html)
    out = []
    for c in chunks:
        try:
            out.append(json.loads('"' + c + '"'))
        except json.JSONDecodeError:
            continue
    return "".join(out)


def parse_campaigns(html: str) -> list[Campaign]:
    payload = extract_payload(html)
    dec = json.JSONDecoder()
    found: dict[str, dict] = {}
    for m in _LIST_RE.finditer(payload):
        try:
            obj, _ = dec.raw_decode(payload, m.start())
        except json.JSONDecodeError:
            continue
        for c in obj.get("campaigns", []):
            if isinstance(c, dict) and c.get("id"):
                found[c["id"]] = c
    if not found:
        raise ScannerError("No campaigns found in Content Rewards page (page format may have changed)")
    return [_to_campaign(c) for c in found.values()]


def _num(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _to_campaign(c: dict) -> Campaign:
    ctype = (c.get("type") or "cpm").lower()
    cap_cents = _num(c.get("maxPayoutCents"))
    return Campaign(
        id=c["id"],
        source="content_rewards",
        name=(c.get("title") or "").replace("$$", "$").strip(),
        brand=(c.get("brand") or "").strip(),
        category=(c.get("category") or "").strip(),
        type=ctype,
        rate_per_1k=_num(c.get("payoutSortRaw")) if ctype == "cpm" else None,
        cap_per_clip=cap_cents / 100 if cap_cents else None,
        budget_total=_num(c.get("budgetTotalRaw")),
        budget_remaining=_num(c.get("availableBudgetRaw")),
        platforms=list(c.get("platforms") or []),
        requires_application=bool(c.get("requiresApplication")),
        description=(c.get("description") or "").strip(),
        url=CAMPAIGN_URL.format(id=c["id"]),
    )


_STATE_WORDS = {"active", "ended", "completed", "paused", "archived", "draft", "closed", "expired", "scheduled"}


def parse_campaign_page(html: str) -> dict | None:
    payload = extract_payload(html)
    states = [s for s in re.findall(r'"status"\s*:\s*"(\w+)"', payload) if s.lower() in _STATE_WORDS]
    if not states:
        return None
    out: dict = {"status": "active" if "active" in (s.lower() for s in states) else states[-1].lower()}
    budget = re.findall(r'"budget"\s*:\s*(\d+)', payload)
    spent = re.findall(r'"budgetSpentCents"\s*:\s*(\d+)', payload)
    if budget:
        total = int(budget[0]) / 100
        out["budget_total"] = total
        out["budget_remaining"] = max(0.0, total - (int(spent[0]) / 100 if spent else 0.0))
    return out


class ContentRewardsScanner(CampaignScanner):
    source = "content_rewards"

    def __init__(self, http: HttpClient, cache_dir: Path, cache_minutes: float = 30,
                 min_gap_seconds: float = 5):
        self.http = http
        self.cache_file = cache_dir / "content_rewards_discover.html"
        self.cache_seconds = cache_minutes * 60
        self.min_gap = min_gap_seconds

    def _get_html(self) -> str:
        if self.cache_file.exists() and time.time() - self.cache_file.stat().st_mtime < self.cache_seconds:
            log.info("Content Rewards: using cached page")
            return self.cache_file.read_text(encoding="utf-8")
        r = self.http.get(DISCOVER_URL, check_robots=True, min_gap=self.min_gap)
        if r.status_code != 200:
            raise ScannerError(f"Content Rewards returned HTTP {r.status_code}")
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(r.text, encoding="utf-8")
        return r.text

    def check_campaign(self, campaign_id: str) -> dict | None:
        """Status and budget from a campaign's own page. Used when a campaign drops off the first page of
        Discover (which is all ClipBot can read), so we don't wrongly treat it as ended."""
        r = self.http.get(CAMPAIGN_URL.format(id=campaign_id), check_robots=True, min_gap=self.min_gap)
        if r.status_code == 404:
            return {"status": "ended"}
        if r.status_code != 200:
            return None
        return parse_campaign_page(r.text)

    def fetch_campaigns(self) -> list[Campaign]:
        campaigns = parse_campaigns(self._get_html())
        log.info("Content Rewards: parsed %d campaigns", len(campaigns))
        return campaigns
