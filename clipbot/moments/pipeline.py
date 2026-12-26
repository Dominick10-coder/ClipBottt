"""Moment finder pipeline.

signals (chat spikes, Twitch clips) -> candidate moments -> [compliance gate] -> audio + loudness
-> local transcript -> signal score -> Claude (Haiku screen, Opus for the best) -> Clip Queue.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from clipbot import compliance
from clipbot.config import ROOT, Config
from clipbot.db import DB, iso, utcnow
from clipbot.monitor.sports_detect import assess
from clipbot.monitor.twitch import TwitchClient
from clipbot.moments.chat import ChatListener, Spike
from clipbot.moments.media import MediaError, download_vod_audio, find_ffmpeg, loudness_spike, to_pcm
from clipbot.moments.scorer import ClaudeScorer, build_prompt
from clipbot.moments.transcribe import format_transcript, transcribe
from clipbot.notify import Notifier
from clipbot.scoring import moment_signal_score

log = logging.getLogger(__name__)
MAX_WINDOW_SECONDS = 240   # longest audio window analyzed for one moment
MERGE_SECONDS = 60


def parse_twitch_duration(s: str) -> float:
    """'2h24m3s' -> 8643.0"""
    total = 0.0
    for num, unit in re.findall(r"(\d+)([hms])", s or ""):
        total += int(num) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def vod_link(video_id: str | None, seconds: float | None) -> str:
    if not video_id:
        return ""
    s = max(0, int(seconds or 0))
    return f"https://www.twitch.tv/videos/{video_id}?t={s // 3600}h{s % 3600 // 60}m{s % 60}s"


def _ts(dt_str: str) -> datetime:
    return datetime.fromisoformat(dt_str.replace("Z", "+00:00"))


class MomentFinder:
    def __init__(self, cfg: Config, db: DB, twitch_getter, notifier: Notifier):
        self.cfg, self.db, self.notifier = cfg, db, notifier
        self.paused = False                           # set by Engine.set_paused
        self._twitch_getter = twitch_getter           # lazy: Engine.twitch property
        mc = cfg.raw.get("moments", {}) or {}
        self.mc = mc
        cc = mc.get("claude", {}) or {}
        self.scorer = ClaudeScorer(db, cfg.secret("ANTHROPIC_API_KEY"), cc.get("screen_model", "claude-haiku-5-5"),
                                   cc.get("final_model", "claude-opus-5-5"), int(cc.get("final_threshold", 70)),
                                   float(cc.get("daily_budget_usd", 0.50)), float(cc.get("credit_usd", 5.0)),
                                   float(cc.get("credit_used_before_usd", 0.0)))
        self.low_credit_pct = float(cc.get("low_credit_alert_pct", 80))
        chat = mc.get("chat", {}) or {}
        self.listener = ChatListener(self.on_spike, dict(
            window=chat.get("window_seconds", 15), baseline_minutes=chat.get("baseline_minutes", 5),
            multiplier=chat.get("spike_multiplier", 3.0), min_messages=chat.get("min_messages", 25),
            cooldown=chat.get("cooldown_seconds", 90), warmup=chat.get("warmup_minutes", 2) * 60))
        self.stream_meta: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.audio_dir = ROOT / "cache" / "audio"

    @property
    def twitch(self) -> TwitchClient:
        return self._twitch_getter()

    @property
    def enabled(self) -> bool:
        return bool(self.mc.get("enabled", True))

    def start(self) -> None:
        if self.enabled and not self.listener.is_alive():
            self.listener.start()

    # ------------------------------------------------------------------ signals
    def update_live(self, live_streams: list[dict]) -> None:
        """Called after each stream check: listen to chat of live watchlist/campaign streamers."""
        watch = [s for s in live_streams if s.get("is_watchlist") and not s.get("restream_risk")]
        extra_n = int(self.mc.get("extra_chat_channels", 10))
        others = sorted((s for s in live_streams if not s.get("is_watchlist") and not s.get("restream_risk")),
                        key=lambda s: -(s.get("viewers") or 0))[:extra_n]
        watch += others                        # more moment options; downloads still follow the compliance gate
        self.stream_meta = {s["user_login"]: s for s in watch}
        if self.enabled:
            self.listener.set_channels({s["user_login"] for s in watch})

    def on_spike(self, spike: Spike) -> None:
        meta = self.stream_meta.get(spike.channel)
        if not meta or self.paused:
            return
        ts = iso(datetime.fromtimestamp(spike.ts, timezone.utc))
        sample = " | ".join(m[:60] for m in spike.sample)
        with self._lock:
            near = self.db.moment_near(spike.channel, ts, MERGE_SECONDS)
            if near:
                if not near.get("chat_count") or spike.count > near["chat_count"]:
                    self.db.update_moment(near["id"], chat_count=spike.count, chat_baseline=spike.baseline,
                                          chat_sample=sample, sources=sorted(set(near["sources"]) | {"chat_spike"}))
                return
            self.db.insert_moment({
                **self._base(meta), "signal_ts": ts, "sources": ["chat_spike"], "chat_count": spike.count,
                "chat_baseline": spike.baseline, "chat_sample": sample, "status": "new"})

    def _base(self, meta: dict) -> dict:
        return {"user_login": meta["user_login"], "user_name": meta.get("user_name"), "user_id": meta.get("user_id"),
                "stream_id": meta.get("stream_id"), "stream_title": meta.get("title"), "category": meta.get("category")}

    def poll_clips(self) -> None:
        """Top viewer-made clips from the last 24h for watchlist/campaign streamers seen in the last 12h."""
        if not self.enabled:
            return
        min_views = int(self.mc.get("min_clip_views", 10))
        since = utcnow() - timedelta(hours=12)
        streamers: dict[str, dict] = {}
        for s in self.db.streams_seen_since(since):
            if s.get("is_watchlist") and s.get("user_id") and not s.get("restream_risk"):
                if s["user_login"] not in streamers or s["last_seen"] > streamers[s["user_login"]]["last_seen"]:
                    streamers[s["user_login"]] = s
        started = (utcnow() - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        added = 0
        for login, s in streamers.items():
            try:
                clips = [c for c in self.twitch.clips(s["user_id"], started) if c.get("view_count", 0) >= min_views]
                vods = {v["id"]: v for v in self.twitch.archive_videos(s["user_id"])} if clips else {}
            except Exception as e:
                log.warning("Clips poll failed for %s: %s", login, e)
                continue
            for c in clips:
                if self.db.clip_seen(c["id"]):
                    continue
                vod = vods.get(c.get("video_id") or "")
                if vod and c.get("vod_offset") is not None:
                    ts = _ts(vod["created_at"]) + timedelta(seconds=c["vod_offset"] + c.get("duration", 30) / 2)
                else:
                    ts = _ts(c["created_at"]) - timedelta(seconds=15)   # clips cover the ~30s before creation
                fields = {"clip_id": c["id"], "clip_url": c["url"], "clip_title": c.get("title", ""),
                          "clip_views": c.get("view_count", 0), "clip_duration": c.get("duration"),
                          "video_id": c.get("video_id") or None, "vod_offset": c.get("vod_offset")}
                with self._lock:
                    near = self.db.moment_near(login, iso(ts), MERGE_SECONDS)
                    if near and not near.get("clip_id"):
                        self.db.update_moment(near["id"], **fields, sources=sorted(set(near["sources"]) | {"clip"}))
                    elif not near:
                        meta = {**s, "stream_id": vod.get("stream_id") if vod else s.get("stream_id")}
                        self.db.insert_moment({**self._base(meta), "signal_ts": iso(ts), "sources": ["clip"],
                                               **fields, "status": "new"})
                        added += 1
        if added:
            log.info("Clips poll: %d new clip moments", added)

    # ------------------------------------------------------------------ processing
    def process(self) -> None:
        if not self.enabled:
            return
        delay = timedelta(minutes=float(self.mc.get("vod_delay_minutes", 4)))
        now = utcnow()
        for m in self.db.moments(("new",), limit=500):
            if _ts(m["signal_ts"]) < now - timedelta(hours=float(self.mc.get("max_age_hours", 72))):
                self.db.update_moment(m["id"], status="expired")
        ready = [m for m in self.db.moments(("new",), limit=200) if _ts(m["signal_ts"]) <= now - delay]
        focus = self.focus_streamers()
        # your focus streamers first (CPU and the Claude budget go to them), then the biggest signals
        ready.sort(key=lambda m: (focus and (m.get("user_login") or "").lower() not in focus,
                                  -(m.get("clip_views") or 0) - 10 * (m.get("chat_count") or 0)))
        for m in ready[: int(self.mc.get("max_per_run", 3))]:
            try:
                self._process_one(m)
            except Exception as e:
                log.exception("Moment %s failed", m["id"])
                self.db.update_moment(m["id"], status="failed", error=str(e)[:300])
        self.db.prune_moments(int(self.mc.get("keep_days", 7)))
        try:
            n = self.backfill_auto_clips()
            if n:
                log.info("Auto-clipped %d earlier moments", n)
        except Exception:
            log.exception("Auto-clip backfill failed")

    def _protect_neighbors(self, m: dict, seg0: float) -> None:
        """A sports broadcast was heard: mark the nearby moments of the same VOD as sports too, and re-render
        their unposted full-screen clips face-only so the broadcast never ends up in a clip."""
        w = self.db.SPORTS_WINDOW
        rows = self.db.query(
            "SELECT id FROM moments WHERE video_id=? AND id!=? AND sports_reaction=0 "
            "AND ABS(COALESCE(segment_start, 0) - ?) <= ?", (m.get("video_id"), m["id"], float(seg0), w))
        for r in rows:
            self.db.update_moment(r["id"], sports_reaction=1)
            for c in self.db.query("SELECT * FROM clips WHERE moment_id=? AND layout IN ('centered','vertical','stacked') "
                                   "AND status IN ('queued','done','failed')", (r["id"],)):
                if self.db.query("SELECT 1 FROM posts WHERE clip_id=?", (c["id"],)):
                    log.warning("Clip %s may show a sports broadcast but already has a post: check it", c["id"])
                    continue
                if c.get("output_path"):
                    Path(c["output_path"]).unlink(missing_ok=True)
                self.db.update_clip(c["id"], layout="facecam", status="queued", output_path=None,
                                    error="Re-rendering face-only: a sports broadcast was on screen")
                log.info("Clip %s: sports broadcast nearby, re-rendering face-only", c["id"])

    def _chat_ratio(self, m: dict) -> float | None:
        return (m["chat_count"] / max(m.get("chat_baseline") or 1, 1)) if m.get("chat_count") else None

    def _process_one(self, m: dict) -> None:
        sports = assess(m.get("stream_title") or "", m.get("category") or "", self.cfg.sports).is_sports_reaction
        allowed, reason = compliance.check(m["user_login"], self.db, self.cfg, m.get("user_name") or "")
        signal = moment_signal_score(self._chat_ratio(m), m.get("clip_views"), None, sports)
        if not allowed:
            self.db.update_moment(m["id"], gate_allowed=0, gate_reason=reason, signal_score=signal,
                                  sports_reaction=int(sports), status="blocked")
            return

        video_id, offset, vod = self._locate(m)
        if not video_id:
            self.db.update_moment(m["id"], gate_allowed=1, gate_reason=reason, signal_score=signal,
                                  sports_reaction=int(sports), status="no_vod",
                                  error="No public VOD for this stream (VODs off or sub-only)")
            return
        before, after = float(self.mc.get("window_before_seconds", 40)), float(self.mc.get("window_after_seconds", 20))
        if m.get("vod_offset") is not None and m.get("clip_id"):
            start, end = m["vod_offset"] - 15, m["vod_offset"] + (m.get("clip_duration") or 30) + 10
        else:
            start, end = offset - before, offset + after
        start = max(0.0, start)
        if not 5 <= end - start <= MAX_WINDOW_SECONDS:
            # a bad VOD offset (e.g. matched to the wrong VOD) once produced a 0-to-hours window: ClipBot then
            # downloaded and transcribed hours of audio and stalled for days. Moments are ~1 minute; refuse the rest.
            self.db.update_moment(m["id"], gate_allowed=1, gate_reason=reason, signal_score=signal,
                                  sports_reaction=int(sports), status="failed",
                                  error=f"Bad VOD window {start:.0f}-{end:.0f}s (offset didn't match the VOD)")
            log.warning("Moment %s skipped: bad VOD window %.0f-%.0f", m["id"], start, end)
            return
        if vod and parse_twitch_duration(vod.get("duration", "")) < end and \
                _ts(m["signal_ts"]) > utcnow() - timedelta(minutes=30):
            return   # VOD hasn't caught up yet; try again next run

        ffmpeg = find_ffmpeg(self.mc.get("ffmpeg_path"))
        src = download_vod_audio(video_id, start, end, self.audio_dir, ffmpeg)
        try:
            audio = to_pcm(src, ffmpeg)
        finally:
            src.unlink(missing_ok=True)      # analysis only: never keep the audio
        spike_db, _peak = loudness_spike(audio)
        segments, words = transcribe(audio, self.mc.get("whisper_model", "small.en"))
        signal = moment_signal_score(self._chat_ratio(m), m.get("clip_views"), spike_db, sports)
        transcript = format_transcript(segments)
        import json
        self.db.update_moment(m["id"], gate_allowed=1, gate_reason=reason, video_id=video_id,
                              segment_start=start, segment_end=end, loudness_spike_db=round(spike_db, 1),
                              transcript=transcript, words_json=json.dumps(words), signal_score=signal,
                              sports_reaction=int(sports), status="analyzed", error=None)
        if signal < float(self.mc.get("prelim_threshold", 30)):
            return
        self._score(self.db.get_moment(m["id"]), transcript, reason)

    def _auto_facecam(self, m: dict) -> dict | None:
        from clipbot.clipper.facecam import detect_facecam
        if not m.get("video_id"):
            return None
        t0 = float(m.get("segment_start") or m.get("best_start") or 0)
        try:
            return detect_facecam(m["video_id"], [t0 + 5, t0 + 20, t0 + 40], find_ffmpeg(self.mc.get("ffmpeg_path")))
        except Exception as e:
            log.warning("Automatic facecam detection failed for %s: %s", m.get("user_login"), e)
            return None

    def backfill_auto_clips(self, limit: int = 2) -> int:
        """Clip recent scored moments that cleared the bar but weren't clipped yet
        (e.g. scored before auto-clipping was switched on, or before a facecam existed)."""
        cc = self.cfg.raw.get("clipper", {}) or {}
        if not cc.get("auto_draft", True):
            return 0
        bar = int(cc.get("auto_draft_min_score", 70))
        since = iso(utcnow() - timedelta(hours=int(cc.get("backfill_hours", 48))))
        rows = self.db.query("SELECT id FROM moments WHERE status='scored' AND final_score>=? AND gate_allowed=1 "
                             "AND signal_ts>=? AND id NOT IN (SELECT moment_id FROM clips) "
                             "ORDER BY final_score DESC LIMIT ?", (bar, since, limit * 3))
        made = 0
        for r in rows:
            if made >= limit:
                break
            key = f"autoclip_tried:{r['id']}"
            if self.db.kv_get(key):
                continue
            self.db.kv_set(key, True)
            m = self.db.get_moment(r["id"])
            note = self._maybe_auto_draft(m, int(m.get("final_score") or 0))
            if note.startswith("Auto-clip queued"):
                made += 1
        return made

    def focus_streamers(self) -> set[str]:
        """clipper.focus_streamers: the only streamers ClipBot auto-clips (empty = everyone allowed)."""
        cc = self.cfg.raw.get("clipper", {}) or {}
        return {str(x).lower() for x in (cc.get("focus_streamers") or [])}

    def _maybe_auto_draft(self, m: dict, score: int) -> str:
        """Queue a draft render for 80+ moments when the streamer's facecam box is set.
        Returns a line for the alert explaining what happened."""
        cc = self.cfg.raw.get("clipper", {}) or {}
        if not cc.get("auto_draft", True) or score < int(cc.get("auto_draft_min_score", 70)):
            return ""
        focus = self.focus_streamers()
        if focus and (m.get("user_login") or "").lower() not in focus:
            return ""                                  # not a focus streamer: clip it by hand from Moments if you want
        if self.db.clip_for_moment(m["id"]):
            return ""
        from clipbot.clipper.layout import default_layout
        layout = default_layout(m.get("category") or "", bool(m.get("sports_reaction")), cc.get("default_layout", "centered"))
        if layout != "centered" and not self.db.kv_get(f"facecam:{m['user_login']}"):
            box = self._auto_facecam(m) if cc.get("auto_facecam", True) else None
            if not box:
                return (f"No auto-clip: ClipBot couldn't find {m.get('user_name')}'s facecam. Draw it once in the "
                        f"clip studio and future moments clip automatically.")
            self.db.kv_set(f"facecam:{m['user_login']}", box)
        from clipbot.clipper.layout import default_layout
        start = float(m.get("best_start") or m.get("segment_start") or 0)
        end = float(m.get("best_end") or start + 30)
        max_len = float(cc.get("auto_max_seconds", 28))
        end = min(max(end, start + 12), start + max_len)      # short clips hold viewers to the end
        hooks = m.get("hooks") or []
        self.db.insert_clip({"moment_id": m["id"], "user_login": m["user_login"], "start_sec": start, "end_sec": end,
                             "layout": layout,
                             "hook": hooks[0] if hooks else None, "captions_text": None, "auto": 1})
        return "Auto-clip queued: it will be ready in the Clips tab in a minute or two."

    def _locate(self, m: dict) -> tuple[str | None, float, dict | None]:
        """Find the VOD for the moment and the moment's offset (seconds) into it."""
        try:
            vods = self.twitch.archive_videos(m["user_id"]) if m.get("user_id") else []
        except Exception as e:
            log.warning("VOD lookup failed: %s", e)
            vods = []
        vod = next((v for v in vods if m.get("video_id") and v["id"] == m["video_id"]), None) or \
              next((v for v in vods if m.get("stream_id") and v.get("stream_id") == m["stream_id"]), None)
        if not vod:
            return (m.get("video_id"), float(m.get("vod_offset") or 0), None) if m.get("video_id") else (None, 0.0, None)
        offset = (_ts(m["signal_ts"]) - _ts(vod["created_at"])).total_seconds()
        return vod["id"], offset, vod

    def _score(self, m: dict, transcript: str, gate_reason: str) -> None:
        campaign = gate_reason.removeprefix("campaign: ") if gate_reason.startswith("campaign:") else None
        pron = ((self.cfg.raw.get("streamers", {}) or {}).get("pronouns", {}) or {}).get((m.get("user_login") or "").lower())
        screen, final = self.scorer.score(build_prompt(m, transcript, campaign, pron))
        for r in (screen, final):
            if r and r.error in ("auth", "credit"):
                what = "rejected your API key" if r.error == "auth" else "says your credit ran out"
                self.notifier.alert(f"claude:{r.error}:{date.today()}", "error", f"Claude {what}",
                                    "Moments are still found and transcribed, but not scored. Check console.anthropic.com.",
                                    bypass_limit=True)
        used = self.scorer.spent_total()
        if self.scorer.credit and used >= self.scorer.credit * self.low_credit_pct / 100:
            self.notifier.alert("claude:low_credit", "low_budget", "⛽ Claude solar fuel running low",
                                f"ClipBot has used about ${used:.2f} of your ${self.scorer.credit:.2f} credit. "
                                "Top up at console.anthropic.com, then raise moments.claude.credit_usd in config.yaml.",
                                bypass_limit=True)
        best = final if final and final.verdict else screen
        if not best.verdict:
            if best.error:
                self.db.update_moment(m["id"], error=("Daily Claude budget reached" if best.error == "budget"
                                                      else f"Claude: {best.error}"))
            return
        v = best.verdict
        seg0 = m.get("segment_start") or 0
        # Claude heard the moment: trust it over the title guess. A broadcast heard in a nearby moment of the
        # same VOD counts too (a watch party doesn't stop between chat spikes).
        sports = bool(v.sports_reaction) or self.db.sports_nearby(m.get("video_id"), seg0, exclude_id=m["id"])
        self.db.update_moment(
            m["id"], screen_score=screen.verdict.score if screen.verdict else None,
            final_score=v.score, model_used=best.model, why=v.why, hooks=v.hooks, title=v.title,
            standalone=int(v.standalone), sports_reaction=int(sports),
            best_start=round(seg0 + max(0.0, v.best_start_sec), 1), best_end=round(seg0 + max(v.best_start_sec + 5, v.best_end_sec), 1),
            status="scored", error=None)
        if v.sports_reaction:
            self._protect_neighbors(m, seg0)
        draft_note = self._maybe_auto_draft(self.db.get_moment(m["id"]), v.score)
        if v.score >= int(self.mc.get("alert_threshold", 80)):
            link = vod_link(m.get("video_id"), seg0 + v.best_start_sec)
            hooks = "\n".join(f"• {h}" for h in v.hooks) + (f"\n\n{draft_note}" if draft_note else "")
            self.notifier.alert(f"moment:{m['id']}", "sports" if v.sports_reaction else "campaign",
                                f"🎬 Clip-worthy ({v.score}): {m.get('user_name')}: {v.title}",
                                f"{v.why}\n\n**Hooks:**\n{hooks}\n\n[✂ Open in clip studio](http://localhost:8765/#clip={m['id']})", link)
