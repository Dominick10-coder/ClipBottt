"""The core loop: campaign scan (every 2h) and stream check (every 5 min), then refresh notes."""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone

from clipbot.config import ROOT, Config
from clipbot.db import DB, utcnow
from clipbot.http import HttpClient, RobotsDisallowed
from clipbot.monitor.sports_detect import assess, find_keywords
from clipbot.monitor.twitch import LiveStream, TwitchClient, TwitchError
from clipbot.notify import Notifier
from clipbot.obsidian import (daily_note_relpath, render_campaign_tracker, render_clip_log, render_clip_queue,
                              render_daily, render_live_now, render_weekly, weekly_note_relpath, write_note)
from clipbot.scanner import Campaign, CampaignScanner, ContentRewardsScanner, ScannerError
from clipbot.scoring import CampaignTerms, budget_left_ratio, score_campaign, score_stream

log = logging.getLogger(__name__)

# Words in campaign titles that are never streamer names
STOPWORDS = set("""
clipping clips clip campaign campaigns official community pool cpm creator creators content
spotted with the and for from your this that into turning characters cash stream streamer streams
twitch kick youtube tiktok reels shorts instagram gaming game games live highlights highlight best
moments moment music song sound fans fan page edits edit podcast show episode season video videos
viral views view brand challenge contest promo program partner partners official network media
reach clipper clippers funnel ruckus gta vice city playthrough first world tour new free paid
""".split())


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


LINK_CATEGORIES = {"streamer", "twitch", "fan page", "content creator", "sports", "sports highlights",
                   "personal brand", "entertainment", "gaming", "gta", "podcasts"}
_CLIP_WORDS = {"clipping", "clips", "clip"}


def _usable(w: str) -> bool:
    return 3 <= len(w) <= 25 and w not in STOPWORDS and not w.isdigit()


def _name_at(words: list[str], i: int, step: int) -> str | None:
    """Read a 1- or 2-word name starting at words[i], walking forward (step=1) or backward (step=-1).
    A two-word name only counts as the pair ("Danny Kim" -> dannykim), never as one half of it."""
    if not (0 <= i < len(words)) or not _usable(words[i]):
        return None
    j = i + step
    if 0 <= j < len(words) and _usable(words[j]):
        a, b = (words[i], words[j]) if step == 1 else (words[j], words[i])
        return a + b if len(a + b) <= 25 else None
    return words[i]


def streamer_candidates(c: Campaign) -> list[str]:
    """Possible Twitch logins named in a campaign (later verified as Twitch partners).
    Only the start of the title, or the words right before "clipping", count, and only for
    streamer-type categories. Fix wrong links with campaigns.streamer_links / ignore_streamer_links."""
    if c.category.lower() not in LINK_CATEGORIES:
        return []
    out: list[str] = []
    sources = [c.name]
    if "clipping" in c.brand.lower():          # e.g. brand "Gattouz0 - Clipping"
        sources.append(c.brand)
    for text in sources:
        text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)          # drop [tags] and (notes)
        text = re.sub(r"\$[\d,.]+[kKmM]?", " ", text)              # drop $ amounts
        words = [w.lower() for w in re.findall(r"[A-Za-z0-9_]+", text)]
        lead = _name_at(words, 0, 1)
        if lead:
            out.append(lead)
        for i, w in enumerate(words):
            if w in _CLIP_WORDS and i > 0:
                name = _name_at(words, i - 1, -1)
                if name:
                    out.append(name)
    return list(dict.fromkeys(out))


class Engine:
    def __init__(self, cfg: Config, db: DB | None = None, dry_run: bool = False):
        self.cfg = cfg
        self.db = db or DB(ROOT / "data" / "clipbot.db")
        self.http = HttpClient()
        n = cfg.notifications
        self.notifier = Notifier(self.db, self.http, cfg.secret("DISCORD_WEBHOOK_URL"),
                                 discord=n.get("discord", True), toast=n.get("toast", True),
                                 max_per_hour=n.get("max_per_hour", 12), dry_run=dry_run)
        cc = cfg.campaigns
        self.scanners: list[CampaignScanner] = [
            ContentRewardsScanner(self.http, ROOT / "cache", cc.get("cache_minutes", 30),
                                  cc.get("min_seconds_between_requests", 5)),
        ]
        self._twitch: TwitchClient | None = None
        self._job_lock = threading.Lock()
        self._moment_lock = threading.Lock()
        self.status: dict[str, str] = {}
        from clipbot.moments.pipeline import MomentFinder
        self.moments = MomentFinder(cfg, self.db, lambda: self.twitch, self.notifier)
        from clipbot.clipper.render import Renderer
        self.renderer = Renderer(cfg, self.db, on_done=self._clip_done)
        from clipbot.poster.manager import PostManager
        self.poster = PostManager(cfg, self.db, self.http, self.notifier, on_change=self._refresh_notes_safe)

    @property
    def twitch(self) -> TwitchClient:
        if self._twitch is None:
            self._twitch = TwitchClient(self.http, self.cfg.secret("TWITCH_CLIENT_ID"),
                                        self.cfg.secret("TWITCH_CLIENT_SECRET"))
        return self._twitch

    # ================================================================ campaigns
    def run_campaign_scan(self) -> None:
        with self._job_lock:
            try:
                self._campaign_scan()
                self.status["campaigns"] = f"OK {datetime.now():%H:%M}"
            except Exception as e:
                log.exception("Campaign scan failed")
                self.status["campaigns"] = f"ERROR {datetime.now():%H:%M}: {e}"
            self._refresh_notes_safe()

    def _campaign_scan(self) -> None:
        cc = self.cfg.campaigns
        first_run = self.db.campaign_count() == 0
        for scanner in self.scanners:
            try:
                found = scanner.fetch_campaigns()
            except (ScannerError, RobotsDisallowed) as e:
                log.error("%s scan failed: %s", scanner.source, e)
                self.notifier.alert(f"error:{scanner.source}:{date.today()}", "error",
                                    f"ClipBot can't read {scanner.source}", str(e), bypass_limit=True)
                continue

            links = self._link_streamers(found)
            new_matched, seen = [], set()
            for c in found:
                seen.add(c.id)
                matched, reason = self._match_campaign(c, links.get(c.id, []))
                ratio = budget_left_ratio(c.budget_total, c.budget_remaining)
                if (c.budget_remaining or 0) <= 0:
                    status = "exhausted"
                elif ratio * 100 < cc.get("low_budget_pct", 20):
                    status = "low_budget"
                else:
                    status = "active"
                terms = CampaignTerms(c.rate_per_1k, c.budget_total, c.budget_remaining,
                                      c.cap_per_clip, c.type == "pool")
                row = {**c.__dict__, "platforms": json.dumps(c.platforms),
                       "requires_application": int(c.requires_application), "status": status,
                       "matched": int(matched), "match_reason": reason,
                       "linked_streamers": json.dumps(links.get(c.id, [])),
                       "score": score_campaign(terms, matched, self.cfg.scoring)}
                is_new = self.db.upsert_campaign(row)

                low_key = f"campaign:low:{c.id}"
                if matched and status == "low_budget":
                    if first_run:
                        self.db.record_alert(low_key, "low_budget", c.name, suppressed=2)   # no day-one spam
                    else:
                        self.notifier.alert(low_key, "low_budget", f"⏳ Budget running out: {c.name}",
                                            f"Only **{ratio * 100:.0f}%** left (${c.budget_remaining:,.0f}). "
                                            f"Post your clips soon.", c.url)
                if is_new and matched:
                    new_matched.append((row, c))
            # Check campaigns that just dropped off Discover BEFORE marking them unlisted, so a still-running
            # campaign never looks inactive (which would block clipping) even for a moment.
            seen |= self._still_running(scanner, seen)
            self.db.mark_unlisted(scanner.source, seen)
            self._recheck_unlisted(scanner, cc)

            rules = self._refresh_stream_rules()
            if first_run:
                n_match = sum(1 for c in found if self._match_campaign(c, links.get(c.id, []))[0])
                self.notifier.alert("bootstrap", "info", "✅ ClipBot is running",
                                    f"Now tracking **{len(found)}** campaigns, **{n_match}** match your niche. "
                                    f"See *Campaign Tracker* in Obsidian.", bypass_limit=True)
            else:
                from clipbot.campaign_rules import describe
                for row, c in sorted(new_matched, key=lambda x: -x[0]["score"]):
                    streams = f"\nStreams that count: **{describe(rules[c.id])}**" if c.id in rules else ""
                    cap = f", cap ${c.cap_per_clip:,.0f}/post" if c.cap_per_clip else ""
                    rate = "pool" if c.type == "pool" else f"${c.rate_per_1k or 0:.2f}/1K"
                    self.notifier.alert(f"campaign:new:{c.id}", "campaign", f"💰 New campaign: {c.name}",
                                        f"**{rate}**{cap} · ${c.budget_remaining or 0:,.0f} budget left\n"
                                        f"{c.category} · {', '.join(c.platforms)}\nWhy: {row['match_reason']}{streams}",
                                        c.url)

    def _refresh_stream_rules(self) -> dict:
        """Read which streams each linked campaign pays for (new or changed campaigns only). {id: rule}"""
        from clipbot.campaign_rules import refresh_rules
        try:
            changed = refresh_rules(self.db, self.http, getattr(getattr(self, "moments", None), "scorer", None))
        except Exception:
            log.exception("Reading campaign stream rules failed")
            return {}
        return {c["id"]: c["stream_rule"] for c in changed}

    def _still_running(self, scanner, seen: set[str], limit: int = 12) -> set[str]:
        """Campaigns that matter, listed last scan but missing now: confirm on their own page."""
        if not hasattr(scanner, "check_campaign"):
            return set()
        rows = [c for c in self.db.query("SELECT * FROM campaigns WHERE source=? AND status!='not_listed' "
                                         "AND status!='ended' AND (matched=1 OR linked_streamers!='[]')", (scanner.source,))
                if c["id"] not in seen][:limit]
        keep = set()
        for c in rows:
            try:
                info = scanner.check_campaign(c["id"])
            except Exception as e:
                log.info("Couldn't re-check campaign %s: %s", c["name"], e)
                keep.add(c["id"])                     # can't tell: don't block clipping over a network error
                continue
            if info and info.get("status") == "active":
                keep.add(c["id"])
                if "budget_remaining" in info:
                    self.db.execute("UPDATE campaigns SET budget_total=?, budget_remaining=? WHERE id=?",
                                    (info.get("budget_total", c["budget_total"]), info["budget_remaining"], c["id"]))
            elif info:
                self.db.execute("UPDATE campaigns SET status='ended' WHERE id=?", (c["id"],))
                log.info("Campaign ended: %s (%s)", c["name"], info["status"])
        return keep

    def _recheck_unlisted(self, scanner, cc: dict, limit: int = 12) -> None:
        """Campaigns that fell off the first page of Discover may still be running. For the ones that matter
        (your niche or linked to a streamer, seen in the last 14 days) check their own page."""
        if not hasattr(scanner, "check_campaign"):
            return
        since = (utcnow() - timedelta(days=14)).isoformat(timespec="seconds")
        rows = self.db.query("SELECT * FROM campaigns WHERE source=? AND status='not_listed' AND last_seen>=? "
                             "AND (matched=1 OR linked_streamers!='[]') ORDER BY score DESC LIMIT ?",
                             (scanner.source, since, limit))
        for c in rows:
            try:
                info = scanner.check_campaign(c["id"])
            except Exception as e:
                log.info("Couldn't re-check campaign %s: %s", c["name"], e)
                continue
            if not info:
                continue
            if info["status"] == "active":
                total = info.get("budget_total", c["budget_total"])
                left = info.get("budget_remaining", c["budget_remaining"])
                ratio = budget_left_ratio(total, left)
                status = "exhausted" if (left or 0) <= 0 else \
                    "low_budget" if ratio * 100 < cc.get("low_budget_pct", 20) else "active"
                self.db.execute("UPDATE campaigns SET status=?, budget_total=?, budget_remaining=? WHERE id=?",
                                (status, total, left, c["id"]))
                log.info("Campaign still running (not on the Discover page): %s", c["name"])
            else:
                self.db.execute("UPDATE campaigns SET status='ended' WHERE id=?", (c["id"],))
                log.info("Campaign ended: %s (%s)", c["name"], info["status"])

    def _match_campaign(self, c: Campaign, linked: list[str]) -> tuple[bool, str]:
        cc = self.cfg.campaigns
        text = f"{c.name} {c.brand} {c.description}"
        norm = normalize(text)
        hits = [w for w in self.cfg.watchlist if w in norm]
        if hits:
            return True, "watchlist: " + ", ".join(hits)
        if linked:
            return True, "streamer: " + ", ".join(linked)
        cats = {x.lower() for x in cc.get("match_categories", [])}
        if c.category.lower() in cats:
            return True, f"category: {c.category}"
        kw = find_keywords(text, cc.get("match_keywords", []))
        if kw:
            return True, "keyword: " + ", ".join(kw[:3])
        return False, ""

    def _link_streamers(self, campaigns: list[Campaign]) -> dict[str, list[str]]:
        """campaign id -> Twitch partner logins named in the campaign title. Cached per campaign."""
        cc = self.cfg.campaigns
        manual = {k: [x.lower() for x in v] for k, v in (cc.get("streamer_links") or {}).items()}
        ignore = {x.lower() for x in cc.get("ignore_streamer_links", [])}
        cache: dict[str, list[str]] = self.db.kv_get("campaign_links_v2", {})
        todo = {c.id: streamer_candidates(c) for c in campaigns if c.id not in cache}
        all_cands = sorted({x for v in todo.values() for x in v})
        if all_cands:
            try:
                partners = {u["login"] for u in self.twitch.users(all_cands)
                            if u.get("broadcaster_type") == "partner"}
                for cid, cands in todo.items():
                    cache[cid] = [x for x in cands if x in partners]
                self.db.kv_set("campaign_links_v2", cache)
            except (TwitchError, Exception) as e:
                log.warning("Couldn't verify campaign streamers on Twitch: %s", e)
        out = {}
        for c in campaigns:
            found = manual.get(c.id) or cache.get(c.id, [])
            out[c.id] = [x for x in found if x not in ignore]
        return out

    # ================================================================ streams
    def run_stream_check(self) -> None:
        with self._job_lock:
            try:
                self._stream_check()
                self.status["streams"] = f"OK {datetime.now():%H:%M}"
            except Exception as e:
                log.exception("Stream check failed")
                self.status["streams"] = f"ERROR {datetime.now():%H:%M}: {e}"
            self.notifier.flush_suppressed_summary()
            self._refresh_notes_safe()

    def _category_ids(self) -> dict[str, str]:
        cached = self.db.kv_get("twitch_game_ids")
        if cached and cached.get("day") == date.today().isoformat():
            return cached["ids"]
        d = self.cfg.discovery
        ids = self.twitch.game_ids(list(d.get("sports_categories", [])) + list(d.get("reaction_categories", [])))
        self.db.kv_set("twitch_game_ids", {"day": date.today().isoformat(), "ids": ids})
        return ids

    def _stream_check(self) -> None:
        d = self.cfg.discovery
        campaigns = [c for c in self.db.campaigns() if c["status"] in ("active", "low_budget")]
        linked: dict[str, dict] = {}
        for c in campaigns:
            for login in c["linked_streamers"]:
                if login not in linked or c["score"] > linked[login]["score"]:
                    linked[login] = c
        watch = set(self.cfg.watchlist) | set(linked) | set(self.db.watch_extra("twitch"))

        streams: dict[str, LiveStream] = {s.stream_id: s for s in self.twitch.streams_for_users(sorted(watch))}
        if d.get("enabled", True):
            min_v = int(d.get("min_viewers", 5000))
            reaction_cats = set(d.get("reaction_categories", []))
            scanned = 0
            for name, gid in self._category_ids().items():
                pages = d.get("just_chatting_pages", 3) if name in reaction_cats else d.get("categories_pages", 1)
                found = self.twitch.top_streams_in_category(gid, pages, min_v)
                scanned += len(found)
                for s in found:
                    streams.setdefault(s.stream_id, s)
            if d.get("all_categories", True):            # the top of all of Twitch, any category
                found = self.twitch.top_streams_in_category(None, int(d.get("all_pages", 3)),
                                                            int(d.get("all_min_viewers", min_v)))
                scanned += len(found)
                for s in found:
                    streams.setdefault(s.stream_id, s)
            log.info("Discovery: %d streams scanned (sports categories + all of Twitch)", scanned)

        camp_texts = [(c, normalize(f"{c['name']} {c['brand']} {c['description']}")) for c in campaigns]
        live_ids: set[str] = set()
        big = int(d.get("big_stream_alert_viewers", 20000))
        for s in streams.values():
            is_watch = s.user_login in watch
            a = assess(s.title, s.category, self.cfg.sports)
            camp = linked.get(s.user_login) or self._campaign_by_text(s, camp_texts)
            terms = None if not camp else CampaignTerms(camp["rate_per_1k"], camp["budget_total"],
                                                        camp["budget_remaining"], camp["cap_per_clip"],
                                                        camp["type"] == "pool")
            score = score_stream(s.viewers, a.relevance, terms, self.cfg.scoring)
            self.db.upsert_stream({
                "stream_id": s.stream_id, "platform": "twitch", "user_id": s.user_id, "user_login": s.user_login,
                "user_name": s.user_name, "title": s.title, "category": s.category, "viewers": s.viewers,
                "started_at": s.started_at, "thumbnail_url": s.thumbnail_url, "is_watchlist": int(is_watch),
                "is_sports_reaction": int(a.is_sports_reaction), "sports_relevance": a.relevance,
                "restream_risk": int(a.restream_risk), "reasons": "; ".join(a.reasons),
                "campaign_id": camp["id"] if camp else None, "score": score})
            live_ids.add(s.stream_id)
            self._stream_alerts(s, a, camp, score, is_watch, big)
        self.db.mark_offline(live_ids, "twitch")
        self.moments.update_live(self.db.live_streams("twitch"))
        log.info("Stream check: %d live tracked (%d watchlist)", len(live_ids),
                 sum(1 for s in streams.values() if s.user_login in watch))

    @staticmethod
    def _campaign_by_text(s: LiveStream, camp_texts: list[tuple[dict, str]]) -> dict | None:
        keys = {normalize(s.user_login), normalize(s.user_name)}
        keys = {k for k in keys if len(k) >= 4}
        hits = [c for c, text in camp_texts if any(k in text for k in keys)]
        return max(hits, key=lambda c: c["score"]) if hits else None

    def _stream_alerts(self, s: LiveStream, a, camp: dict | None, score: float, is_watch: bool, big: int) -> None:
        camp_line = (f"💰 Campaign: [{camp['name']}]({camp['url']})" if camp else "No paid campaign")
        body = (f"**{s.title}**\n{s.category} · {s.viewers:,} viewers · score {score:.0f}\n{camp_line}"
                + ("\n⚠️ Possible restream: don't clip." if a.restream_risk else ""))
        if is_watch:
            sent = False
            if a.is_sports_reaction and not self.db.alert_exists(f"live:{s.stream_id}"):
                sent = self.notifier.alert(f"live:{s.stream_id}", "sports",
                                           f"🏀 {s.user_name} is LIVE with a sports reaction!", body, s.url, s.thumbnail_url)
                if sent:
                    self.db.record_alert(f"sports:{s.stream_id}", "sports", s.user_name, suppressed=2)
            else:
                self.notifier.alert(f"live:{s.stream_id}", "live", f"🟣 {s.user_name} is live", body, s.url, s.thumbnail_url)
            if a.is_sports_reaction:
                self.notifier.alert(f"sports:{s.stream_id}", "sports",
                                    f"🏀 {s.user_name} switched to a sports reaction", body, s.url, s.thumbnail_url)
        elif a.is_sports_reaction and not a.restream_risk and s.viewers >= big:
            self.notifier.alert(f"big:{s.stream_id}", "big_stream",
                                f"🔥 Big sports reaction: {s.user_name} ({s.viewers:,} viewers)", body, s.url, s.thumbnail_url)

    # ================================================================ notes
    def _refresh_notes_safe(self) -> None:
        try:
            self.refresh_notes()
        except Exception:
            log.exception("Writing Obsidian notes failed")

    def refresh_notes(self) -> None:
        now = datetime.now()
        folder = self.cfg.vault_dir
        campaigns = self.db.campaigns()
        names = {c["id"]: c["name"] for c in campaigns}
        live = self.db.live_streams()
        write_note(folder, "Campaign Tracker.md", render_campaign_tracker(campaigns, now))
        write_note(folder, "Live Now.md", render_live_now(live, self.cfg.watchlist, now, names))
        write_note(folder, "Clip Queue.md", render_clip_queue(self.db.moments(limit=200), now))
        write_note(folder, "Clip Log.md", render_clip_log(self.db.clips(), now))

        midnight_local = datetime.combine(date.today(), datetime.min.time()).astimezone()
        since = midnight_local.astimezone(timezone.utc)
        today_streams = [s for s in self.db.streams_seen_since(since) if not s["restream_risk"]]
        new_today = sorted(self.db.campaigns_first_seen_since(since), key=lambda c: (-c["matched"], -c["score"]))
        top_campaigns = [c for c in campaigns if c["matched"] and c["status"] in ("active", "low_budget")]
        write_note(folder, daily_note_relpath(date.today()),
                   render_daily(date.today(), today_streams, top_campaigns, new_today,
                                self.db.alerts_sent_since(since), now))
        # weekly report: this week, plus last week (so it's final after Sunday)
        for week_start in (date.today() - timedelta(days=date.today().weekday()),
                           date.today() - timedelta(days=date.today().weekday() + 7)):
            self._write_weekly(folder, week_start, now)

    def week_posts(self, week_start: date) -> list[dict]:
        start = datetime.combine(week_start, datetime.min.time()).astimezone().astimezone(timezone.utc)
        end = start + timedelta(days=7)
        return self.db.query(
            "SELECT p.*, c.hook, m.user_name, k.name AS campaign_name, k.rate_per_1k, k.cap_per_clip, "
            "k.type AS campaign_type FROM posts p LEFT JOIN clips c ON c.id=p.clip_id "
            "LEFT JOIN moments m ON m.id=c.moment_id LEFT JOIN campaigns k ON k.id=p.campaign_id "
            "WHERE COALESCE(p.posted_at, p.queued_at) >= ? AND COALESCE(p.posted_at, p.queued_at) < ? "
            "ORDER BY COALESCE(p.posted_at, p.queued_at)", (start.isoformat(timespec="seconds"),
                                                           end.isoformat(timespec="seconds")))

    def _write_weekly(self, folder, week_start: date, now: datetime) -> None:
        posts = self.week_posts(week_start)
        if not posts and week_start != date.today() - timedelta(days=date.today().weekday()):
            return
        secs = self.db.work_seconds(week_start.isoformat(), (week_start + timedelta(days=6)).isoformat())
        fee = float((self.cfg.raw.get("poster", {}) or {}).get("platform_fee", 0.10))
        write_note(folder, weekly_note_relpath(week_start), render_weekly(week_start, posts, secs, now, fee))

    # ================================================================ daily clip report
    def run_daily_report(self) -> None:
        from clipbot.reports import run_daily_report
        try:
            res = run_daily_report(self)
            self.status["report"] = f"OK {datetime.now():%m-%d %H:%M} ({res['clips']} clips)"
        except Exception as e:
            log.exception("Daily report failed")
            self.status["report"] = f"ERROR {datetime.now():%H:%M}: {e}"

    # ================================================================ YouTube discovery
    def run_youtube_discovery(self) -> None:
        yc = self.cfg.raw.get("youtube", {}) or {}
        if not yc.get("enabled", True) or not self.cfg.secret("YOUTUBE_API_KEY"):
            self.status["youtube"] = "off (add YOUTUBE_API_KEY to .env)"
            return
        from clipbot.monitor.youtube import YouTubeLive
        try:
            yt = YouTubeLive(self.http, self.cfg.secret("YOUTUBE_API_KEY"))
            found = yt.search_live(list(yc.get("queries") or []), int(yc.get("per_query", 25)), yc.get("region", "US"))
        except Exception as e:
            log.warning("YouTube discovery failed: %s", e)
            self.status["youtube"] = f"ERROR {datetime.now():%H:%M}: {e}"
            return
        watch = set(self.db.watch_extra("youtube"))
        min_v = int(yc.get("min_viewers", 500))
        live_ids = set()
        for s in found:
            if s.viewers < min_v and s.channel_id not in watch:
                continue
            a = assess(s.title, "YouTube Live", self.cfg.sports)
            sid = f"yt:{s.video_id}"
            self.db.upsert_stream({
                "stream_id": sid, "platform": "youtube", "user_id": s.channel_id, "user_login": f"yt:{s.channel_id}",
                "user_name": s.channel_name, "title": s.title, "category": "YouTube Live", "viewers": s.viewers,
                "started_at": s.started_at, "thumbnail_url": s.thumbnail_url, "is_watchlist": int(s.channel_id in watch),
                "is_sports_reaction": int(a.is_sports_reaction), "sports_relevance": a.relevance,
                "restream_risk": int(a.restream_risk), "reasons": "; ".join(a.reasons), "campaign_id": None,
                "score": score_stream(s.viewers, a.relevance, None, self.cfg.scoring)})
            live_ids.add(sid)
        self.db.mark_offline(live_ids, "youtube")
        self.status["youtube"] = f"OK {datetime.now():%H:%M} ({len(live_ids)} live)"
        log.info("YouTube discovery: %d live streams", len(live_ids))
        self._refresh_notes_safe()

    # ================================================================ posting (Phase 4)
    def run_post_tracking(self) -> None:
        try:
            self.poster.track()
            self.status["posts"] = f"OK {datetime.now():%H:%M}"
        except Exception as e:
            log.exception("Post tracking failed")
            self.status["posts"] = f"ERROR {datetime.now():%H:%M}: {e}"

    # ================================================================ moments (Phase 2)
    def run_clip_poll(self) -> None:
        with self._moment_lock:
            try:
                self.moments.poll_clips()
            except Exception:
                log.exception("Clip poll failed")

    def run_moment_processing(self) -> None:
        with self._moment_lock:
            try:
                self.moments.process()
                self.status["moments"] = f"OK {datetime.now():%H:%M}"
            except Exception as e:
                log.exception("Moment processing failed")
                self.status["moments"] = f"ERROR {datetime.now():%H:%M}: {e}"
        self._refresh_notes_safe()

    def _clip_done(self, clip: dict, moment: dict) -> None:
        if clip.get("auto"):
            self.notifier.alert(f"clip:{clip['id']}", "campaign", f"🎬 Draft ready: {moment.get('user_name')}: "
                                f"{moment.get('title') or ''}",
                                f"{(clip['end_sec'] - clip['start_sec']):.0f}s, {clip['layout']} layout\n"
                                f"Hook: {clip.get('hook') or '-'}\n[Review it in the 🎬 Clips tab](http://localhost:8765/#clips)",
                                bypass_limit=True)
        self._refresh_notes_safe()

    # ================================================================ pause (tray + chat assistant)
    @property
    def paused(self) -> bool:
        return bool(self.db.kv_get("paused", False))

    def set_paused(self, paused: bool) -> None:
        """Stop/restart scanning, moment processing, chat listening and rendering. The dashboard and the
        chat assistant keep running so you can resume from them. Remembered across restarts."""
        self.db.kv_set("paused", bool(paused))
        self.moments.paused = bool(paused)
        self.renderer.hold = bool(paused)
        sched = getattr(self, "sched", None)
        if sched is not None and sched.running:
            sched.pause() if paused else sched.resume()
        log.info("Paused" if paused else "Resumed")
        for cb in list(getattr(self, "pause_listeners", [])):
            try:
                cb(bool(paused))
            except Exception:
                log.exception("Pause listener failed")

    def run_all_once(self) -> None:
        self.run_campaign_scan()
        self.run_stream_check()
