"""Daily clip report: everything ClipBot clipped since the last report, ready for you to post by hand.

At `reports.daily_time` (default 04:00) ClipBot:
  1. collects finished clips since the previous report (first run: the last 24 hours),
  2. writes a caption for each (hook + the campaign's required hashtags + your defaults),
  3. puts each clip and a matching .txt caption into clips/Ready to post/<date>/,
  4. writes Obsidian note ClipBot/Reports/<date>.md,
  5. sends a Discord message (and Windows toast) with the count and the best clips.
"""
from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from clipbot.db import DB, iso, utcnow
from clipbot.obsidian.writer import HEADER, cell, fmt_ts
from clipbot.poster.compose import build_caption, default_hashtags, extract_hashtags

log = logging.getLogger(__name__)


def _local(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%b %d, %I:%M %p").replace(" 0", " ")
    except ValueError:
        return ts


def report_clips(db: DB, cfg, since: str, until: str) -> list[dict]:
    """Finished clips created in [since, until), with campaign info and a ready-to-paste caption."""
    from clipbot import compliance
    from clipbot.compliance import campaigns_for
    pc = cfg.raw.get("poster", {}) or {}
    rows = db.query("SELECT c.*, m.user_name, m.title AS moment_title, m.final_score, m.category, m.sports_reaction, "
                    "m.hooks, m.why, m.video_id, m.stream_id, m.stream_title, m.signal_ts FROM clips c LEFT JOIN moments m ON m.id=c.moment_id "
                    "WHERE c.status='done' AND c.created_at>=? AND c.created_at<? ORDER BY m.final_score DESC, c.id",
                    (since, until))
    campaigns = {c["name"]: c for c in db.campaigns()}
    out = []
    for r in rows:
        ok, reason = compliance.check(r["user_login"], db, cfg, r.get("user_name") or "")
        all_camps = campaigns_for(r["user_login"], db, r.get("user_name") or "", moment=r)
        camp = all_camps[0] if all_camps else None
        required = []
        for cc in all_camps:                           # include every campaign's required hashtags
            saved = db.kv_get(f"campaign_tags:{cc['id']}")
            for t in (saved if saved is not None else extract_hashtags(cc.get("description") or "")):
                if t.lower() not in {x.lower() for x in required}:
                    required.append(t)
        tags = default_hashtags(r.get("user_name") or r["user_login"], bool(r.get("sports_reaction")), required,
                                pc.get("default_hashtags", []), int(pc.get("max_hashtags", 8)))
        text = r.get("hook") or r.get("moment_title") or ""
        posted = db.query("SELECT platform, url FROM posts WHERE clip_id=? AND status IN ('posted','manual','in_drafts')",
                          (r["id"],))
        out.append({**r, "campaign": camp, "campaigns": all_camps, "required_tags": required, "caption": build_caption(text, tags),
                    "length": round((r.get("end_sec") or 0) - (r.get("start_sec") or 0)), "posted": posted})
    return out


def stage_files(clips: list[dict], folder: Path) -> list[Path]:
    """Copy (or hard-link) each clip into the day's Ready-to-post folder with a caption .txt beside it."""
    folder.mkdir(parents=True, exist_ok=True)
    made = []
    for i, c in enumerate(clips, 1):
        src = Path(c.get("output_path") or "")
        if not src.exists():
            continue
        score = int(c.get("final_score") or 0)
        stem = f"{i:02d}_{score}_{c['user_login']}_{c['id']}"
        dst = folder / f"{stem}.mp4"
        if not dst.exists():
            try:
                os.link(src, dst)              # same drive: no extra disk space
            except OSError:
                shutil.copy2(src, dst)
        lines = [c["caption"], ""]
        camps = c.get("campaigns") or ([c["campaign"]] if c.get("campaign") else [])
        if camps:
            lines.append(f"Submit your TikTok link to {'each of these campaigns' if len(camps) > 1 else 'this campaign'}:")
            for cc in camps:
                pay = "prize pool" if cc.get("type") == "pool" else f"${(cc.get('rate_per_1k') or 0):.2f} per 1K views"
                lines.append(f"- {cc['name']} ({pay}): {cc['url']}")
        else:
            lines.append("No paid campaign right now (posted for followers).")
        (folder / f"{stem}.txt").write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        made.append(dst)
    return made


def render_report(day: datetime, clips: list[dict], since: str, folder: Path, generated_at: datetime) -> str:
    lines = [f"# Clip report: {day:%A, %B %d}".replace(" 0", " "), "", HEADER.format(ts=fmt_ts(generated_at)),
             f"Clips ClipBot made between {_local(since)} and {generated_at:%I:%M %p}".replace(" 0", " ") +
             f". Files and captions are in `{folder}`.", ""]
    if not clips:
        lines.append("_No new clips this time. ClipBot clips moments Claude scores high enough from streamers with an "
                     "active campaign (or ones you allowed)._")
        return "\n".join(lines) + "\n"
    camp_count = sum(1 for c in clips if c.get("campaign"))
    n = len(clips)
    lines += [f"**{n} clip{'s' if n != 1 else ''} ready**, {camp_count} for paid campaigns.", "",
              "| # | Score | Streamer | Clip | Length | Campaign | Posted |", "|---:|---:|---|---|---:|---|---|"]
    for i, c in enumerate(clips, 1):
        camp = c.get("campaign")
        pay = (f"{cell(camp['name'], 40)} (${camp['rate_per_1k']:.2f}/1K)" if camp and camp.get("type") != "pool"
               else cell(camp["name"], 40) if camp else "none")
        posted = ", ".join(p["platform"] for p in c["posted"]) or "not yet"
        lines.append(f"| {i} | {int(c.get('final_score') or 0)} | {cell(c.get('user_name'), 24)} "
                     f"| {cell(c.get('moment_title') or c.get('hook'), 60)} | {c['length']}s | {pay} | {posted} |")
    lines += ["", "## Captions", ""]
    for i, c in enumerate(clips, 1):
        lines += [f"### {i}. {cell(c.get('user_name'), 30)}: {cell(c.get('moment_title') or '', 90)}",
                  f"File: `{i:02d}_{int(c.get('final_score') or 0)}_{c['user_login']}_{c['id']}.mp4`"]
        if c.get("why"):
            lines.append(f"Why it works: {' '.join(str(c['why']).split())}")
        for cc in c.get("campaigns") or ([c["campaign"]] if c.get("campaign") else []):
            lines.append(f"Submit after posting: [{cell(cc['name'], 60)}]({cc['url']})")
        lines += ["", "```", c["caption"], "```", ""]
    return "\n".join(lines).rstrip() + "\n"


def run_daily_report(engine) -> dict:
    """Build and deliver the report. Returns a small summary (also used by tests and the dashboard)."""
    db, cfg = engine.db, engine.cfg
    now = utcnow()
    since = db.kv_get("report_last_at") or iso(now - timedelta(hours=24))
    until = iso(now)
    clips = report_clips(db, cfg, since, until)
    local_now = datetime.now()
    clip_root = Path((cfg.raw.get("clipper", {}) or {}).get("output_dir") or (Path(__file__).resolve().parent.parent / "clips"))
    folder = clip_root / "Ready to post" / local_now.strftime("%Y-%m-%d")
    staged = stage_files(clips, folder) if clips else []
    from clipbot.obsidian import write_note
    write_note(cfg.vault_dir, f"Reports/{local_now:%Y-%m-%d}.md", render_report(local_now, clips, since, folder, local_now))
    db.kv_set("report_last_at", until)
    if clips:
        top = "\n".join(f"{i}. **{c.get('user_name')}** ({int(c.get('final_score') or 0)}): {c.get('moment_title') or c.get('hook') or ''}"
                        + (f" · {c['campaign']['name']}" if c.get("campaign") else "") for i, c in enumerate(clips[:5], 1))
        body = (f"{top}\n\nAll {len(clips)} clips and their captions are in:\n`{folder}`\n"
                f"Also in Obsidian: ClipBot/Reports/{local_now:%Y-%m-%d}.\n[Open the Clips tab](http://localhost:8765/#clips)")
        title = f"🎬 Daily clip report: {len(clips)} clip{'s' if len(clips) != 1 else ''} ready to post"
    else:
        body = "No new clips since the last report. ClipBot keeps scanning."
        title = "🎬 Daily clip report: no new clips"
    engine.notifier.alert(f"report:{local_now:%Y-%m-%d}", "campaign", title, body, bypass_limit=True)
    log.info("Daily report: %d clips, staged %d files in %s", len(clips), len(staged), folder)
    return {"clips": len(clips), "staged": len(staged), "folder": str(folder)}
