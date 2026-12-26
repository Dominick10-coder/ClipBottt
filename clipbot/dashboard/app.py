"""Local dashboard (http://localhost:8765). Bound to 127.0.0.1 only: not reachable from other devices."""
from __future__ import annotations

import logging
import threading
from pathlib import Path

import os
import subprocess

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from clipbot import compliance
from clipbot.clipper.layout import LayoutError, check_layout_allowed, default_layout, validate_box
from clipbot.config import ROOT

from clipbot.obsidian.writer import STATUS_LABEL, _vod_link, moment_score, moment_signals

log = logging.getLogger(__name__)
PAGE = Path(__file__).with_name("index.html")


def moment_view(m: dict) -> dict:
    link = _vod_link(m.get("video_id"), m.get("best_start") or m.get("segment_start"))
    return {
        "id": m["id"], "score": round(moment_score(m)), "scored_by": m.get("model_used") or ("signals" if m.get("signal_score") is not None else ""),
        "streamer": m.get("user_name") or m.get("user_login"), "login": m.get("user_login"),
        "title": m.get("title") or m.get("clip_title") or (m.get("stream_title") or "")[:60],
        "stream_title": m.get("stream_title"), "category": m.get("category"),
        "when": m.get("signal_ts"), "signals": moment_signals(m),
        "status": m.get("status"), "status_label": STATUS_LABEL.get(m.get("status"), m.get("status")),
        "gate_reason": m.get("gate_reason"), "error": m.get("error"),
        "sports": bool(m.get("sports_reaction")), "starred": bool(m.get("starred")),
        "why": m.get("why"), "hooks": m.get("hooks") or [], "transcript": m.get("transcript"),
        "vod_url": link, "clip_url": m.get("clip_url"),
        "cut": [m.get("best_start"), m.get("best_end")] if m.get("best_start") is not None else None,
        "can_clip": bool(m.get("gate_allowed")) and bool(m.get("video_id")) and m.get("status") in ("scored", "analyzed"),
    }


def clip_view(c: dict) -> dict:
    return {"id": c["id"], "moment_id": c["moment_id"], "streamer": c.get("user_name") or c.get("user_login"),
            "title": c.get("moment_title"), "score": c.get("final_score"), "status": c.get("status"),
            "auto": bool(c.get("auto")), "layout": c.get("layout"), "hook": c.get("hook"),
            "length": round((c.get("end_sec") or 0) - (c.get("start_sec") or 0), 1), "error": c.get("error"),
            "created": c.get("created_at"), "render_seconds": c.get("render_seconds"),
            "video_url": f"/api/clips/{c['id']}/video" if c.get("status") == "done" else None,
            "file": c.get("output_path")}


def create_app(engine) -> FastAPI:
    app = FastAPI(title="ClipBot", docs_url=None, redoc_url=None)
    db = engine.db

    @app.get("/", response_class=HTMLResponse)
    def index():
        return PAGE.read_text(encoding="utf-8")

    @app.get("/api/moments")
    def moments(show: str = "active"):
        if show == "dismissed":
            rows = db.moments(("dismissed",))
        else:
            rows = [m for m in db.moments(limit=300) if m.get("status") not in ("dismissed", "expired")]
            if show == "scored":
                rows = [m for m in rows if m.get("status") == "scored"]
            elif show == "starred":
                rows = [m for m in rows if m.get("starred")]
        return [moment_view(m) for m in rows]

    @app.post("/api/moments/{mid}/dismiss")
    def dismiss(mid: int):
        if not db.get_moment(mid):
            raise HTTPException(404)
        db.update_moment(mid, status="dismissed")
        return {"ok": True}

    @app.post("/api/moments/{mid}/star")
    def star(mid: int):
        m = db.get_moment(mid)
        if not m:
            raise HTTPException(404)
        db.update_moment(mid, starred=0 if m.get("starred") else 1)
        return {"ok": True, "starred": not m.get("starred")}

    def _moment_or_404(mid: int) -> dict:
        m = db.get_moment(mid)
        if not m:
            raise HTTPException(404, "Moment not found")
        return m

    def _gate(m: dict) -> None:
        ok, reason = compliance.check(m["user_login"], db, engine.cfg, m.get("user_name") or "")
        if not ok:
            raise HTTPException(403, f"Blocked by compliance gate: {reason}")

    @app.get("/api/moments/{mid}/editor")
    def editor(mid: int):
        from clipbot.clipper.render import clip_words
        m = _moment_or_404(mid)
        ok, reason = compliance.check(m["user_login"], db, engine.cfg, m.get("user_name") or "")
        start = float(m.get("best_start") if m.get("best_start") is not None else (m.get("segment_start") or 0))
        end = float(m.get("best_end") if m.get("best_end") is not None else start + 30)
        sports = bool(m.get("sports_reaction"))
        layout = default_layout(m.get("category") or "", sports,
                                (engine.cfg.raw.get("clipper", {}) or {}).get("default_layout", "centered"))
        last = db.clip_for_moment(mid)
        return {
            "moment": moment_view(m), "login": m["user_login"], "video_id": m.get("video_id"),
            "segment": [m.get("segment_start"), m.get("segment_end")], "start": start, "end": end,
            "captions": " ".join(w["word"] for w in clip_words(m, start, end, None)),
            "layout": layout, "stacked_allowed": layout != "facecam" and (m.get("category") or "").lower()
            not in ("just chatting", "special events", "sports", "irl", "talk shows & podcasts", "music"),
            "centered_allowed": layout != "facecam",
            "facecam": db.kv_get(f"facecam:{m['user_login']}"), "allowed": ok, "gate_reason": reason,
            "last_clip": clip_view({**last, "user_name": m.get("user_name"), "moment_title": m.get("title")}) if last else None,
        }

    @app.get("/api/moments/{mid}/captions")
    def captions(mid: int, start: float, end: float):
        from clipbot.clipper.render import clip_words
        return {"text": " ".join(w["word"] for w in clip_words(_moment_or_404(mid), start, end, None))}

    @app.get("/api/moments/{mid}/frame")
    def frame(mid: int, at: float | None = None):
        from clipbot.clipper.render import grab_frame
        from clipbot.moments.media import MediaError, find_ffmpeg
        m = _moment_or_404(mid)
        _gate(m)
        if not m.get("video_id"):
            raise HTTPException(400, "No VOD for this moment")
        t = at if at is not None else float(m.get("best_start") or m.get("segment_start") or 0) + 3
        out = ROOT / "cache" / "frames" / f"{m['video_id']}_{int(t)}.jpg"
        try:
            return FileResponse(grab_frame(m["video_id"], t, out, find_ffmpeg()), media_type="image/jpeg")
        except MediaError as e:
            raise HTTPException(502, str(e))

    @app.post("/api/facecam/{login}")
    def save_facecam(login: str, box: dict = Body(...)):
        try:
            b = validate_box(box)
        except (LayoutError, KeyError, TypeError, ValueError) as e:
            raise HTTPException(400, str(e))
        db.kv_set(f"facecam:{login.lower()}", b)
        return {"ok": True, "box": b}

    @app.post("/api/clips")
    def create_clip(req: dict = Body(...)):
        m = _moment_or_404(int(req.get("moment_id", 0)))
        _gate(m)
        if not m.get("video_id"):
            raise HTTPException(400, "No VOD for this moment")
        try:
            start, end = float(req["start"]), float(req["end"])
            layout = req.get("layout") or default_layout(m.get("category") or "", bool(m.get("sports_reaction")),
                                                         (engine.cfg.raw.get("clipper", {}) or {}).get("default_layout", "centered"))
            if layout != "centered" and not db.kv_get(f"facecam:{m['user_login']}"):
                raise HTTPException(400, "Draw the facecam box first (or use the centered layout)")
            check_layout_allowed(layout, m.get("category") or "", bool(m.get("sports_reaction")))
        except LayoutError as e:
            raise HTTPException(400, str(e))
        except (KeyError, ValueError):
            raise HTTPException(400, "start and end are required")
        if not 3 <= end - start <= 180:
            raise HTTPException(400, "Clip must be between 3 seconds and 3 minutes")
        cid = db.insert_clip({"moment_id": m["id"], "user_login": m["user_login"], "start_sec": start, "end_sec": end,
                              "layout": layout, "hook": (req.get("hook") or "").strip() or None,
                              "captions_text": req.get("captions"), "auto": 0})
        return {"ok": True, "clip_id": cid}

    @app.get("/api/clips")
    def list_clips():
        """Each clip with its campaign (name, rate, link to submit), a ready caption and posting status."""
        from clipbot.campaign_rules import describe
        from clipbot.compliance import campaigns_for
        from clipbot.reports import report_clips
        raw = db.clips()
        rows = [clip_view(c) for c in raw]
        focus = {str(x).lower() for x in ((engine.cfg.raw.get("clipper", {}) or {}).get("focus_streamers") or [])}
        extra = {c["id"]: c for c in report_clips(db, engine.cfg, "2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00")}
        for r, c in zip(rows, raw):
            e = extra.get(r["id"])
            if e is not None:
                camps = e.get("campaigns") or []
            else:                                    # not rendered yet: same campaign check, from its moment
                m = db.get_moment(c["moment_id"]) if c.get("moment_id") else None
                camps = campaigns_for(c["user_login"], db, c.get("user_name") or "", moment=m) if m else []
            r["campaigns"] = [{"id": x["id"], "name": x["name"], "url": x["url"], "type": x["type"], "rate": x["rate_per_1k"],
                               "budget_left": x.get("budget_remaining"), "status": x["status"],
                               "streams": describe(x.get("stream_rule")),
                               "rule_source": (x.get("stream_rule") or {}).get("source")}
                              for x in camps]
            r["campaign"] = r["campaigns"][0] if r["campaigns"] else None
            r["caption"] = (e or {}).get("caption", "")
            posts = db.query("SELECT platform, status, url, submitted FROM posts WHERE clip_id=? "
                             "AND status NOT IN ('failed', 'cancelled') ORDER BY id DESC", (r["id"],))
            r["posted_url"] = next((p["url"] for p in posts if p["url"]), None)
            r["posted"] = any(p["status"] in ("posted", "manual", "in_drafts") for p in posts)
            r["submitted"] = any(p["submitted"] for p in posts)
            r["focus"] = (c.get("user_login") or "").lower() in focus
        return rows

    @app.post("/api/clips/{cid}/submitted")
    def clip_submitted(cid: int, set: int | None = None):
        """You submitted this clip's TikTok post to its campaign. Toggles, or ?set=1 / ?set=0 sets it
        (the dashboard's Submit buttons use set=1, so clicking Submit twice never un-marks it)."""
        from clipbot.db import iso
        c = db.get_clip(cid)
        if not c:
            raise HTTPException(404, "Clip not found")
        post = (db.query("SELECT * FROM posts WHERE clip_id=? AND platform='tiktok' AND status NOT IN ('failed', 'cancelled') "
                         "ORDER BY id DESC LIMIT 1",
                         (cid,)) or [None])[0]
        if not post:                                  # posted by hand and not matched yet: record it now
            m = db.get_moment(c["moment_id"]) or {}
            ok, reason = compliance.check(c["user_login"], db, engine.cfg, m.get("user_name") or "")
            camp = next((x for x in db.campaigns() if reason == f"campaign: {x['name']}"), None)
            pid = db.insert_post({"clip_id": cid, "platform": "tiktok", "campaign_id": camp["id"] if camp else None,
                                  "status": "manual"})
            db.update_post(pid, sent_at=iso(), submitted=1, submitted_at=iso())
            return {"ok": True, "submitted": True}
        now = (0 if post["submitted"] else 1) if set is None else (1 if set else 0)
        if now != int(post["submitted"] or 0):
            db.update_post(post["id"], submitted=now, submitted_at=iso() if now else None)
        return {"ok": True, "submitted": bool(now)}

    @app.get("/api/clips/{cid}/video")
    def clip_video(cid: int):
        c = db.get_clip(cid)
        if not c or c.get("status") != "done" or not c.get("output_path") or not os.path.exists(c["output_path"]):
            raise HTTPException(404, "Clip file not found")
        return FileResponse(c["output_path"], media_type="video/mp4")

    @app.post("/api/report/now")
    def report_now():
        from clipbot.reports import run_daily_report
        return run_daily_report(engine)

    @app.post("/api/report/open-folder")
    def report_folder():
        from datetime import datetime as _dt
        root_dir = Path((engine.cfg.raw.get("clipper", {}) or {}).get("output_dir") or ROOT / "clips") / "Ready to post"
        folder = root_dir / _dt.now().strftime("%Y-%m-%d")
        target = folder if folder.exists() else root_dir
        target.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["explorer", os.path.normpath(target)])
        return {"ok": True, "folder": str(target)}

    @app.post("/api/clips/{cid}/reveal")
    def reveal(cid: int):
        c = db.get_clip(cid)
        if not c or not c.get("output_path") or not os.path.exists(c["output_path"]):
            raise HTTPException(404, "Clip file not found")
        subprocess.Popen(["explorer", "/select,", os.path.normpath(c["output_path"])])
        return {"ok": True}

    # ================================================================ chat assistant (the bubble)
    from clipbot.assistant import Assistant, updates_since
    bot = Assistant(engine)
    is_paused = lambda: bool(getattr(engine, "paused", False))

    @app.get("/api/assistant")
    def assistant_state():
        return {"history": bot.history()[-60:], "paused": is_paused(), "spent_today": round(bot.spent_today(), 4),
                "budget": bot.daily_budget}

    @app.post("/api/assistant")
    def assistant_ask(body: dict = Body(...)):
        out = bot.ask(str(body.get("text", "")))
        return {**out, "paused": is_paused()}

    @app.post("/api/assistant/clear")
    def assistant_clear():
        bot.clear()
        return {"ok": True}

    @app.get("/api/assistant/updates")
    def assistant_updates(since: str | None = None):
        return {"updates": updates_since(db, since), "paused": is_paused()}

    @app.post("/api/clips/{cid}/retry")
    def retry(cid: int):
        c = db.get_clip(cid)
        if not c or c.get("status") != "failed":
            raise HTTPException(400, "Only failed clips can be retried")
        db.update_clip(cid, status="queued", error=None)
        return {"ok": True}

    # ================================================================ posting (Phase 4)
    def _poster():
        p = getattr(engine, "poster", None)
        if p is None:
            raise HTTPException(503, "Posting isn't running")
        return p

    def _campaign_tags(c: dict) -> list[str]:
        from clipbot.poster.compose import extract_hashtags
        saved = db.kv_get(f"campaign_tags:{c['id']}")
        return saved if saved is not None else extract_hashtags(c.get("description") or "")

    @app.get("/api/accounts")
    def accounts():
        return _poster().accounts()

    @app.post("/api/accounts/{platform}/connect")
    def connect(platform: str):
        p = _poster()
        if platform not in p.platforms:
            raise HTTPException(404, "Unknown platform")
        ok, why = p.platforms[platform].configured()
        if not ok:
            raise HTTPException(400, why)
        p.start_connect(platform)
        return {"ok": True}

    @app.post("/api/accounts/{platform}/disconnect")
    def disconnect(platform: str):
        p = _poster()
        if platform not in p.platforms:
            raise HTTPException(404, "Unknown platform")
        p.platforms[platform].disconnect()
        return {"ok": True}

    @app.get("/api/posting")
    def posting_pace():
        """How long since your last TikTok post, so posts stay a couple of hours apart (posting in bursts split
        TikTok's test audience: your Dec 14 burst got 7-28 views each)."""
        from datetime import datetime, timezone
        gap = float((engine.cfg.raw.get("poster", {}) or {}).get("min_gap_minutes", 120))
        rows = db.query("SELECT COALESCE(posted_at, sent_at, queued_at) t FROM posts WHERE platform='tiktok' "
                        "AND status IN ('posted', 'manual', 'uploading') ORDER BY t DESC LIMIT 50")
        times = []
        for r in rows:
            try:
                times.append(datetime.fromisoformat(str(r["t"]).replace("Z", "+00:00")))
            except (TypeError, ValueError):
                continue
        now = datetime.now(timezone.utc)
        last = max(times) if times else None
        mins = (now - last).total_seconds() / 60 if last else None
        return {"last_post_at": last.isoformat() if last else None,
                "minutes_since": round(mins) if mins is not None else None, "min_gap_minutes": gap,
                "wait_minutes": max(0, round(gap - mins)) if mins is not None else 0,
                "posts_last_24h": sum(1 for t in times if (now - t).total_seconds() < 86400)}

    @app.get("/api/clips/{cid}/compose")
    def compose(cid: int):
        from clipbot.poster.compose import build_caption, default_hashtags, youtube_title
        c = db.get_clip(cid)
        if not c:
            raise HTTPException(404, "Clip not found")
        m = db.get_moment(c["moment_id"]) or {}
        pc = engine.cfg.raw.get("poster", {}) or {}
        campaigns = [x for x in db.campaigns() if x["status"] in ("active", "low_budget")]
        ok, reason = compliance.check(c["user_login"], db, engine.cfg, m.get("user_name") or "")
        default = None
        if reason.startswith("campaign: "):
            default = next((x for x in campaigns if x["name"] == reason.removeprefix("campaign: ")), None)
        options = sorted(campaigns, key=lambda x: (x is not default, not x["matched"], -x["score"]))
        text = c.get("hook") or m.get("title") or ""
        req = _campaign_tags(default) if default else []
        tags = default_hashtags(m.get("user_name") or c["user_login"], bool(m.get("sports_reaction")), req,
                                pc.get("default_hashtags", []), int(pc.get("max_hashtags", 8)))
        return {
            "clip_id": cid, "video_url": f"/api/clips/{cid}/video", "streamer": m.get("user_name"),
            "campaign_id": default["id"] if default else None,
            "campaigns": [{"id": x["id"], "name": x["name"], "rate": x["rate_per_1k"], "type": x["type"],
                           "required_tags": _campaign_tags(x), "platforms": x["platforms"], "url": x["url"]}
                          for x in options[:40]],
            "text": text, "hashtags": " ".join(tags), "caption": build_caption(text, tags),
            "title": youtube_title(text), "accounts": _poster().accounts(),
            "posts": [{"platform": p["platform"], "status": p["status"], "url": p["url"]}
                      for p in db.query("SELECT * FROM posts WHERE clip_id=? AND status NOT IN ('failed', 'cancelled')",
                                        (cid,))],
        }

    @app.post("/api/campaigns/{camp_id}/tags")
    def save_tags(camp_id: str, body: dict = Body(...)):
        from clipbot.poster.compose import normalize_tags
        if not db.get_campaign(camp_id):
            raise HTTPException(404, "Campaign not found")
        tags = normalize_tags(body.get("tags") or "")
        db.kv_set(f"campaign_tags:{camp_id}", tags)
        return {"ok": True, "tags": tags}

    @app.post("/api/campaigns/{camp_id}/streams")
    def set_streams(camp_id: str, body: dict = Body(...)):
        """Which streams count, set by you: {"mode": "any" | "dates" | "vods" | "auto", "values": "..."}.
        dates: YYYY-MM-DD, comma separated. vods: Twitch VOD links or ids. auto: let ClipBot read the brief again."""
        import re as _re
        from clipbot.campaign_rules import describe
        from clipbot.db import iso
        if not db.get_campaign(camp_id):
            raise HTTPException(404, "Campaign not found")
        mode, values = (body.get("mode") or "").strip(), str(body.get("values") or "")
        if mode == "auto":
            db.set_stream_rule(camp_id, None)        # read again on the next campaign scan
            return {"ok": True, "streams": "Checking the brief on the next scan"}
        rule = {"kind": mode, "dates": [], "vod_ids": [], "title_words": [], "recent_days": None,
                "source": "manual", "checked_at": iso()}
        if mode == "dates":
            rule["dates"] = sorted(set(_re.findall(r"\d{4}-\d{2}-\d{2}", values)))
            if not rule["dates"]:
                raise HTTPException(400, "Give dates like 2026-12-25")
            rule["summary"] = "Streams on " + ", ".join(rule["dates"])
        elif mode == "vods":
            rule["vod_ids"] = sorted(set(_re.findall(r"(?:videos/)?(\d{6,})", values)))
            if not rule["vod_ids"]:
                raise HTTPException(400, "Paste Twitch VOD links (twitch.tv/videos/...)")
            rule["summary"] = "Only VOD " + ", ".join(rule["vod_ids"])
        elif mode == "any":
            rule["summary"] = "Any stream"
        else:
            raise HTTPException(400, "mode must be any, dates, vods or auto")
        db.set_stream_rule(camp_id, rule)
        return {"ok": True, "streams": describe(rule)}

    @app.post("/api/clips/{cid}/post")
    def approve_and_post(cid: int, body: dict = Body(...)):
        """The ONLY way anything gets posted: you clicked Approve & Post."""
        from clipbot.poster.compose import build_caption, missing_required, normalize_tags, youtube_title
        from clipbot.poster.tiktok import PENDING_LIMIT
        p = _poster()
        c = db.get_clip(cid)
        if not c or c.get("status") != "done":
            raise HTTPException(400, "Clip isn't rendered yet")
        m = db.get_moment(c["moment_id"]) or {}
        ok, reason = compliance.check(c["user_login"], db, engine.cfg, m.get("user_name") or "")
        if not ok:
            raise HTTPException(403, f"Blocked by compliance gate: {reason}")
        platforms = [x for x in body.get("platforms") or [] if x in p.platforms]
        if not platforms:
            raise HTTPException(400, "Pick at least one platform")
        for name in platforms:
            if not p.platforms[name].connected():
                raise HTTPException(400, f"{p.platforms[name].label} isn't connected")
        if "tiktok" in platforms and p.tiktok_pending() >= PENDING_LIMIT:
            raise HTTPException(400, f"TikTok allows {PENDING_LIMIT} unposted drafts per 24h. Post the drafts "
                                     "waiting in your TikTok inbox first.")
        camp_id = body.get("campaign_id") or None
        camp = db.get_campaign(camp_id) if camp_id else None
        tags = normalize_tags(body.get("hashtags") or "")
        caption = build_caption(body.get("text") or "", tags)
        if camp:
            missing = missing_required(caption, _campaign_tags(camp))
            if missing and not body.get("allow_missing_tags"):
                raise HTTPException(400, "The campaign requires these hashtags: " + " ".join(missing))
        title = youtube_title(body.get("title") or body.get("text") or "")
        ids = []
        for name in platforms:
            if db.query("SELECT id FROM posts WHERE clip_id=? AND platform=? AND status='posted'", (cid, name)):
                continue                                     # already live there: never double-post
            db.execute("UPDATE posts SET status='cancelled' WHERE clip_id=? AND platform=? "
                       "AND status IN ('queued', 'in_drafts', 'manual')", (cid, name))
            ids.append(db.insert_post({"clip_id": cid, "platform": name, "campaign_id": camp_id,
                                       "title": title, "caption": caption}))
        if not ids:
            raise HTTPException(400, "Already posted to those platforms")
        return {"ok": True, "post_ids": ids}

    @app.post("/api/clips/{cid}/manual")
    def post_manually(cid: int, body: dict = Body(...)):
        """You upload the clip yourself; ClipBot records it and finds the public post afterwards."""
        from clipbot.db import iso
        from clipbot.poster.compose import build_caption, missing_required, normalize_tags
        c = db.get_clip(cid)
        if not c or c.get("status") != "done":
            raise HTTPException(400, "Clip isn't rendered yet")
        platform = body.get("platform") or "tiktok"
        if platform not in ("tiktok", "youtube", "instagram"):
            raise HTTPException(400, "Unknown platform")
        camp_id = body.get("campaign_id") or None
        camp = db.get_campaign(camp_id) if camp_id else None
        caption = build_caption(body.get("text") or "", normalize_tags(body.get("hashtags") or ""))
        if camp:
            missing = missing_required(caption, _campaign_tags(camp))
            if missing and not body.get("allow_missing_tags"):
                raise HTTPException(400, "The campaign requires these hashtags: " + " ".join(missing))
        if db.query("SELECT id FROM posts WHERE clip_id=? AND platform=? AND status='posted'", (cid, platform)):
            raise HTTPException(400, "This clip is already live on that platform")
        db.execute("UPDATE posts SET status='cancelled' WHERE clip_id=? AND platform=? "
                   "AND status IN ('queued', 'in_drafts', 'manual')", (cid, platform))
        pid = db.insert_post({"clip_id": cid, "platform": platform, "campaign_id": camp_id, "caption": caption,
                              "title": body.get("title") or "", "status": "manual"})
        db.update_post(pid, sent_at=iso())
        return {"ok": True, "post_id": pid, "caption": caption, "file": c.get("output_path")}

    @app.post("/api/posts/{pid}/reveal")
    def reveal_post_file(pid: int):
        r = db.get_post(pid)
        c = db.get_clip(r["clip_id"]) if r else None
        if not c or not c.get("output_path") or not os.path.exists(c["output_path"]):
            raise HTTPException(404, "Clip file not found")
        subprocess.Popen(["explorer", "/select,", os.path.normpath(c["output_path"])])
        return {"ok": True}

    @app.get("/api/posts")
    def list_posts():
        from clipbot.poster.compose import engagement_rate, post_earnings
        fee = float((engine.cfg.raw.get("poster", {}) or {}).get("platform_fee", 0.10))
        rows = db.query("SELECT p.*, c.hook, c.user_login, m.user_name, k.name AS campaign_name, k.url AS campaign_url, "
                        "k.rate_per_1k, k.cap_per_clip, k.type AS campaign_type FROM posts p "
                        "LEFT JOIN clips c ON c.id=p.clip_id LEFT JOIN moments m ON m.id=c.moment_id "
                        "LEFT JOIN campaigns k ON k.id=p.campaign_id WHERE p.status!='cancelled' ORDER BY p.id DESC LIMIT 300")
        out = []
        for r in rows:
            _g, net = (0.0, 0.0) if r.get("campaign_type") == "pool" else post_earnings(
                r.get("views_latest"), r.get("rate_per_1k"), r.get("cap_per_clip"), fee)
            out.append({k: r.get(k) for k in ("id", "clip_id", "platform", "status", "url", "error", "caption", "title",
                                               "platform_status", "publish_id", "likes_latest",
                                               "comments_latest", "shares_latest",
                                               "views_1h", "views_24h", "views_7d", "views_latest", "submitted",
                                               "posted_at", "queued_at", "campaign_name", "campaign_url", "hook",
                                               "user_name", "campaign_type")} | {"est_net": net,
                        "engagement": engagement_rate(r.get("views_latest"), r.get("likes_latest"),
                                                      r.get("comments_latest"), r.get("shares_latest"))})
        return out

    @app.post("/api/posts/{pid}/submitted")
    def mark_submitted(pid: int, set: int | None = None):
        from clipbot.db import iso
        r = db.get_post(pid)
        if not r:
            raise HTTPException(404)
        now = (0 if r.get("submitted") else 1) if set is None else (1 if set else 0)
        if now != int(r.get("submitted") or 0):
            db.update_post(pid, submitted=now, submitted_at=iso() if now else None)
        return {"ok": True, "submitted": bool(now)}

    @app.post("/api/posts/{pid}/link")
    def set_link(pid: int, body: dict = Body(...)):
        """Paste the public link yourself (e.g. if ClipBot couldn't match a TikTok draft)."""
        import re as _re
        from clipbot.db import iso
        r = db.get_post(pid)
        if not r:
            raise HTTPException(404)
        url = (body.get("url") or "").strip()
        if not _re.match(r"^https://(www\.|m\.|vm\.)?(tiktok\.com|youtube\.com|youtu\.be|instagram\.com)/", url):
            raise HTTPException(400, "That doesn't look like a TikTok, YouTube or Instagram link")
        vid = _re.search(r"/video/(\d+)", url)
        db.update_post(pid, url=url, status="posted", posted_at=r.get("posted_at") or iso(),
                       external_id=vid.group(1) if vid else r.get("external_id"))
        return {"ok": True}

    @app.post("/api/posts/{pid}/views")
    def set_views(pid: int, body: dict = Body(...)):
        """Type a view count yourself (TikTok without video.list, or to correct a number)."""
        from clipbot.db import utcnow
        from clipbot.poster.manager import manual_view_fields
        r = db.get_post(pid)
        if not r or r.get("status") != "posted":
            raise HTTPException(400, "Only live posts have views")
        try:
            views = int(str(body.get("views", "")).replace(",", "").strip())
        except ValueError:
            raise HTTPException(400, "Views must be a number")
        if views < 0:
            raise HTTPException(400, "Views can't be negative")
        db.update_post(pid, **manual_view_fields(r, views, utcnow()))
        return {"ok": True}

    @app.post("/api/posts/check")
    def check_posts():
        """Run the TikTok status check + view tracking right now."""
        _poster().track()
        return {"ok": True}

    @app.post("/api/posts/{pid}/resend")
    def resend(pid: int):
        """Send a TikTok draft again (e.g. it never showed up in your inbox)."""
        r = db.get_post(pid)
        if not r or r.get("platform") != "tiktok" or r.get("status") not in ("in_drafts", "failed"):
            raise HTTPException(400, "Only TikTok drafts can be re-sent")
        db.update_post(pid, status="queued", error=None, publish_id=None, platform_status=None)
        return {"ok": True}

    @app.post("/api/posts/{pid}/cancel")
    def cancel_post(pid: int):
        """Forget an upload you won't post (e.g. an old draft). Doesn't touch TikTok itself."""
        r = db.get_post(pid)
        if not r or r.get("status") not in ("queued", "in_drafts", "manual", "failed"):
            raise HTTPException(400, "Only posts that aren't live can be cancelled")
        db.update_post(pid, status="cancelled")
        return {"ok": True}

    @app.post("/api/posts/{pid}/retry")
    def retry_post(pid: int):
        r = db.get_post(pid)
        if not r or r.get("status") != "failed":
            raise HTTPException(400, "Only failed posts can be retried")
        db.update_post(pid, status="queued", error=None)
        return {"ok": True}

    @app.post("/api/worktime")
    def worktime(body: dict = Body(...)):
        from datetime import date as _date
        secs = max(0, min(int(body.get("seconds") or 0), 120))
        if secs:
            db.add_work_seconds(_date.today().isoformat(), secs)
        return {"ok": True}

    def planets(limit: int = 12) -> list[dict]:
        """Who to draw in the sky: streamers you watch first, then the biggest discovered streams."""
        live = [s for s in db.live_streams() if not s.get("restream_risk")]
        live.sort(key=lambda s: (not s.get("is_watchlist"), not s.get("campaign_id"), -(s.get("viewers") or 0)))
        return [{"name": s["user_name"], "login": s["user_login"], "viewers": s["viewers"], "title": s["title"],
                 "platform": s.get("platform") or "twitch", "watched": bool(s.get("is_watchlist"))} for s in live[:limit]]

    @app.get("/api/discover")
    def discover(platform: str = "", q: str = ""):
        camps = {c["id"]: c["name"] for c in db.campaigns()}
        rows = []
        for s in db.live_streams():
            plat = s.get("platform") or "twitch"
            if platform and plat != platform:
                continue
            text = f"{s.get('user_name')} {s.get('title')} {s.get('category')}".lower()
            if q and q.lower() not in text:
                continue
            login = s["user_login"]
            rows.append({
                "platform": plat, "login": login, "name": s.get("user_name"), "title": s.get("title"),
                "category": s.get("category"), "viewers": s.get("viewers") or 0, "watched": bool(s.get("is_watchlist")),
                "campaign": camps.get(s.get("campaign_id") or ""), "sports": bool(s.get("is_sports_reaction")),
                "restream": bool(s.get("restream_risk")),
                "url": (f"https://twitch.tv/{login}" if plat == "twitch" else
                        f"https://www.youtube.com/watch?v={s['stream_id'].removeprefix('yt:')}"),
                "in_config": plat == "twitch" and login in engine.cfg.watchlist,
                "can_clip": plat == "twitch" and compliance.check(login, db, engine.cfg, s.get("user_name") or "")[0]})
        rows.sort(key=lambda r: -r["viewers"])
        return {"rows": rows[:400], "youtube_enabled": bool(engine.cfg.secret("YOUTUBE_API_KEY")),
                "counts": {"twitch": sum(1 for r in rows if r["platform"] == "twitch"),
                           "youtube": sum(1 for r in rows if r["platform"] == "youtube")}}

    @app.post("/api/allow")
    def allow(body: dict = Body(...)):
        """Let ClipBot clip a streamer without a paid campaign (you checked their clipping rules)."""
        login = str(body.get("login") or "").strip().lower()
        if not login or login.startswith("yt:"):
            raise HTTPException(400, "Clipping is Twitch-only for now")
        cur = [x for x in (db.kv_get("allowed_extra", []) or []) if x != login]
        if body.get("on", True):
            cur.append(login)
            db.set_watch("twitch", login, True)          # allowed streamers are watched too (chat + moments)
            db.execute("UPDATE streams SET is_watchlist=1 WHERE user_login=?", (login,))
            # give recent blocked moments of theirs another look
            db.execute("UPDATE moments SET status='new', error=NULL WHERE user_login=? AND status='blocked' "
                       "AND signal_ts>=datetime('now','-20 hours')", (login,))
        db.kv_set("allowed_extra", cur)
        return {"ok": True, "allowed": cur}

    @app.post("/api/watch")
    def watch(body: dict = Body(...)):
        plat = body.get("platform") or "twitch"
        login = str(body.get("login") or "").strip()
        if plat not in ("twitch", "youtube") or not login:
            raise HTTPException(400, "platform and login are required")
        key = login.removeprefix("yt:") if plat == "youtube" else login.lower()
        db.set_watch(plat, key, bool(body.get("on", True)))
        db.execute("UPDATE streams SET is_watchlist=? WHERE user_login=?",
                   (1 if body.get("on", True) else 0, login if plat == "youtube" else key))
        return {"ok": True, "watching": db.watch_extra(plat)}

    @app.get("/api/status")
    def status():
        finder = getattr(engine, "moments", None)
        return {
            "jobs": engine.status,
            "claude_spent_today": round(finder.scorer.spent_today(), 6) if finder else 0,
            "claude_daily_budget": finder.scorer.daily_budget if finder else 0,
            "claude_spent_total": round(finder.scorer.spent_total(), 6) if finder else 0,
            "claude_credit": finder.scorer.credit if finder else 0,
            "clips_rendering": sum(1 for c in db.clips(50) if c["status"] in ("queued", "rendering")),
            "listening_to": sorted(finder.listener.joined) if finder else [],
            "live": planets(),
            "watched_live": sum(1 for s in db.live_streams() if s.get("is_watchlist")),
            "discovered_live": sum(1 for s in db.live_streams() if not s.get("is_watchlist")),
        }

    return app


def start_dashboard(engine, port: int = 8765) -> threading.Thread:
    import uvicorn
    config = uvicorn.Config(create_app(engine), host="127.0.0.1", port=port, log_level="warning",
                            log_config=None)
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True, name="dashboard")
    t.start()
    log.info("Dashboard on http://localhost:%d", port)
    return t
