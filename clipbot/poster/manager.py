"""Posting queue + view tracking + submission reminders.

Nothing is ever posted unless a row was created by you clicking "Approve & Post" in the dashboard
(auto-drafted clips are only rendered, never posted).
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from clipbot.db import DB, iso, utcnow
from clipbot.notify import Notifier
from clipbot.poster.base import Platform, PostError
from clipbot.poster.instagram import Instagram
from clipbot.poster.tiktok import PENDING_LIMIT, TikTok, iso_from_unix, match_post
from clipbot.poster.youtube import YouTube

log = logging.getLogger(__name__)
MILESTONES = (("views_1h", timedelta(hours=1)), ("views_24h", timedelta(hours=24)), ("views_7d", timedelta(days=7)))


def _ts(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def due_milestones(post: dict, now: datetime) -> list[str]:
    """Milestone columns whose time has come but aren't filled yet."""
    posted = _ts(post.get("posted_at"))
    if not posted:
        return []
    return [col for col, age in MILESTONES if post.get(col) is None and now - posted >= age]


def _norm_text(s: str) -> str:
    import re
    return " ".join(re.sub(r"#\w+|[^a-z0-9 ]", " ", (s or "").lower()).split())


_COMMON = set("""the and for with that this was are you your his her him she they them what when then just like
lol omg wait not but out all got get gets can cant cannot dont will its it's who how why from into over about after
before has have had did does doing being been were one two first last more most very really live stream streamer
clip clips viral fyp foryou foryoupage reacts reaction react says said goes going gonna wants want lose loses lost
win wins won""".split())


def _topic_words(text: str, skip: set[str]) -> set[str]:
    return {w for w in _norm_text(text).split() if len(w) >= 3 and w not in _COMMON and w not in skip}


def match_clip_to_caption(description: str, clips: list[dict], min_ratio: float = 0.72) -> dict | None:
    """Which clip is this TikTok caption about?
    1) ClipBot's own first line (hook) appears in the caption, or nearly does;
    2) otherwise the caption's topic words (e.g. 'super bowl', 'fncs', 'rapid') against each clip's hook, title and
       reason. Needs a clear winner, so two similar clips never get mixed up."""
    from difflib import SequenceMatcher
    desc = _norm_text(description)
    if len(desc) < 6:
        return None
    best, best_r = None, 0.0
    for c in clips:
        hook = _norm_text(c.get("hook") or c.get("moment_title") or "")
        if len(hook) < 6:
            continue
        r = 1.0 if hook in desc else SequenceMatcher(None, hook, desc[: len(hook) + 20]).ratio()
        if r > best_r:
            best, best_r = c, r
    if best_r >= min_ratio:
        return best
    scored = []
    for c in clips:
        skip = {_norm_text(c.get("user_login") or ""), *(_norm_text(c.get("user_name") or "").split())}
        clip_words = _topic_words(" ".join(str(c.get(k) or "") for k in ("hook", "moment_title", "why")), skip)
        shared = _topic_words(description, skip) & clip_words
        scored.append((len(shared), c))
    scored.sort(key=lambda x: -x[0])
    if scored and scored[0][0] >= 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def manual_view_fields(post: dict, views: int, now: datetime) -> dict:
    """Fields to save when you type a view count yourself: latest + any milestone that's due."""
    fields = {"views_latest": int(views), "views_checked_at": now.isoformat(timespec="seconds")}
    for col in due_milestones(post, now):
        fields[col] = int(views)
    return fields


def needs_refresh(post: dict, now: datetime) -> bool:
    """Fetch views if a milestone is due, or the latest count is >6h old (first 30 days only)."""
    posted = _ts(post.get("posted_at"))
    if not posted or not post.get("external_id"):
        return False
    if due_milestones(post, now):
        return True
    checked = _ts(post.get("views_checked_at"))
    return now - posted < timedelta(days=30) and (not checked or now - checked > timedelta(hours=6))


class PostManager(threading.Thread):
    def __init__(self, cfg, db: DB, http, notifier: Notifier, on_change=None):
        super().__init__(daemon=True, name="poster")
        self.cfg, self.db, self.notifier, self.on_change = cfg, db, notifier, on_change
        self.platforms: dict[str, Platform] = {p.name: p for p in (TikTok(cfg, http), YouTube(cfg, http),
                                                                   Instagram(cfg, http))}
        self._halt = threading.Event()

    def stop(self) -> None:
        self._halt.set()

    # ---------------- accounts ----------------
    def accounts(self) -> list[dict]:
        out = []
        for p in self.platforms.values():
            ok, why = p.configured()
            out.append({"platform": p.name, "label": p.label, "configured": ok, "setup_hint": why,
                        "connected": p.connected(), "account": p.account_name(), "connecting": p.connecting,
                        "error": p.connect_error,
                        **({"pending_drafts": self.tiktok_pending(), "pending_limit": PENDING_LIMIT,
                            "auto_views": p.can_read_videos()} if p.name == "tiktok" else {})})
        return out

    def start_connect(self, name: str) -> None:
        p = self.platforms[name]
        if p.connecting:                        # a previous sign-in is still waiting: cancel it, start over
            from clipbot.poster.base import CANCEL
            for ev in CANCEL.values():
                ev.set()
            for _ in range(30):
                if not p.connecting:
                    break
                threading.Event().wait(0.2)

        def run():
            p.connecting, p.connect_error = True, None
            try:
                p.connect()
                log.info("%s connected", p.label)
            except Exception as e:
                p.connect_error = str(e)
                log.warning("%s connect failed: %s", p.label, e)
            finally:
                p.connecting = False
        threading.Thread(target=run, daemon=True, name=f"connect-{name}").start()

    def tiktok_pending(self) -> int:
        since = iso(utcnow() - timedelta(hours=24))
        return len(self.db.query("SELECT id FROM posts WHERE platform='tiktok' AND status IN ('queued','uploading','in_drafts') "
                                 "AND queued_at>=?", (since,)))

    # ---------------- queue ----------------
    def run(self) -> None:
        self.db.execute("UPDATE posts SET status='queued' WHERE status='uploading'")
        while not self._halt.is_set():
            job = self.db.next_queued_post()
            if not job:
                self._halt.wait(5)
                continue
            self._publish(job)

    def _publish(self, job: dict) -> None:
        p = self.platforms.get(job["platform"])
        clip = self.db.get_clip(job["clip_id"])
        try:
            if not p or not p.connected():
                raise PostError(f"{job['platform']} isn't connected")
            if not clip or clip.get("status") != "done" or not clip.get("output_path") or not Path(clip["output_path"]).exists():
                raise PostError("Clip file is missing")
            self.db.update_post(job["id"], status="uploading", error=None)
            res = p.publish(Path(clip["output_path"]), job.get("title") or "", job.get("caption") or "")
        except Exception as e:
            log.exception("Posting %s to %s failed", job["id"], job["platform"])
            self.db.update_post(job["id"], status="failed", error=str(e)[:400])
            self._changed()
            return
        now = iso()
        self.db.update_post(job["id"], status=res.status, external_id=res.external_id, url=res.url, sent_at=now,
                            posted_at=now if res.status == "posted" else None, error=None,
                            publish_id=res.publish_id)
        log.info("Post %s -> %s: %s %s", job["id"], job["platform"], res.status, res.url or "")
        if res.status == "in_drafts":
            self.notifier.alert(f"post:drafts:{job['id']}", "info", "📲 Clip is in your TikTok drafts",
                                "Open TikTok, tap the inbox notification and post it publicly. The caption is in the "
                                "dashboard (📈 Posts → Copy caption). ClipBot finds the public post on its own.",
                                bypass_limit=True)
        self._changed()

    def _changed(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                log.exception("on_change failed")

    # ---------------- tracking (scheduled every 10 min) ----------------
    def track(self) -> None:
        self._link_tiktok()
        now = utcnow()
        posted = self.db.query("SELECT * FROM posts WHERE status='posted'")
        by_platform: dict[str, list[dict]] = {}
        for post in posted:
            if needs_refresh(post, now):
                by_platform.setdefault(post["platform"], []).append(post)
        for name, rows in by_platform.items():
            p = self.platforms.get(name)
            if not p or not p.connected():
                continue
            if name == "tiktok" and not p.can_read_videos():
                continue                         # views are entered by hand (✏ Update views)
            try:
                counts = p.stats([r["external_id"] for r in rows])
            except Exception as e:
                log.warning("Stats check for %s failed: %s", name, e)
                continue
            for r in rows:
                if r["external_id"] not in counts:
                    continue
                st = counts[r["external_id"]]
                v = st["views"]
                fields = {"views_latest": v, "views_checked_at": iso(), "likes_latest": st.get("likes"),
                          "comments_latest": st.get("comments"), "shares_latest": st.get("shares")}
                for col in due_milestones(r, now):
                    fields[col] = v
                self.db.update_post(r["id"], **fields)
        self._remind()
        self._changed()

    def refresh_tiktok_status(self) -> None:
        """Ask TikTok how each upload is doing (processing / sent to inbox / failed)."""
        tt = self.platforms["tiktok"]
        if not tt.connected():
            return
        for post in self.db.query("SELECT * FROM posts WHERE platform='tiktok' AND status='in_drafts' "
                                  "AND publish_id IS NOT NULL"):
            try:
                st, why = tt.upload_status(post["publish_id"])
            except Exception as e:
                log.warning("TikTok status check failed: %s", e)
                continue
            if st:
                fields = {"platform_status": st}
                if st.upper() == "FAILED":
                    fields.update(status="failed", error=f"TikTok couldn't process the upload: {why or 'no reason given'}")
                self.db.update_post(post["id"], **fields)

    def adopt_manual_posts(self, videos: list[dict]) -> int:
        """You posted a clip yourself (e.g. from the Ready to post folder) without telling ClipBot.
        Match public TikTok videos to recent clips by caption and start tracking them."""
        from clipbot import compliance
        known = {r["external_id"] for r in self.db.query("SELECT external_id FROM posts WHERE platform='tiktok' "
                                                          "AND external_id IS NOT NULL")}
        clips = self.db.query("SELECT c.*, m.user_name, m.title AS moment_title FROM clips c "
                              "LEFT JOIN moments m ON m.id=c.moment_id WHERE c.status='done' "
                              "AND c.created_at>=? AND c.id NOT IN (SELECT clip_id FROM posts WHERE platform='tiktok' "
                              "AND status NOT IN ('cancelled', 'failed'))",
                              (iso(utcnow() - timedelta(days=14)),))
        made = 0
        for v in sorted(videos, key=lambda v: int(v.get("create_time", 0))):
            if str(v.get("id")) in known or not clips:
                continue
            clip = match_clip_to_caption(v.get("video_description") or v.get("title") or "", clips)
            if not clip:
                continue
            ok, reason = compliance.check(clip["user_login"], self.db, self.cfg, clip.get("user_name") or "")
            camp = None
            if reason.startswith("campaign: "):
                camp = next((c for c in self.db.campaigns() if c["name"] == reason.removeprefix("campaign: ")), None)
            pid = self.db.insert_post({"clip_id": clip["id"], "platform": "tiktok", "campaign_id": camp["id"] if camp else None,
                                       "caption": v.get("video_description") or "", "status": "posted"})
            self.db.update_post(pid, external_id=str(v["id"]), url=v.get("share_url"),
                                posted_at=iso_from_unix(v["create_time"]), sent_at=iso_from_unix(v["create_time"]),
                                views_latest=int(v.get("view_count") or 0), likes_latest=int(v.get("like_count") or 0),
                                comments_latest=int(v.get("comment_count") or 0), shares_latest=int(v.get("share_count") or 0))
            clips = [c for c in clips if c["id"] != clip["id"]]
            known.add(str(v["id"]))
            made += 1
            log.info("Recognised a TikTok post you made by hand -> clip %s", clip["id"])
        return made

    def _link_tiktok(self) -> None:
        """Find the public TikTok post for drafts you've posted from the app."""
        self.refresh_tiktok_status()
        waiting = self.db.query("SELECT * FROM posts WHERE platform='tiktok' AND status IN ('in_drafts', 'manual') "
                                "ORDER BY sent_at")
        tt = self.platforms["tiktok"]
        if not tt.connected() or not tt.can_read_videos():
            return                               # without video.list you paste the link yourself
        try:
            videos = tt.list_public_videos()
        except Exception as e:
            log.warning("TikTok video list failed: %s", e)
            return
        taken = {r["external_id"] for r in self.db.query("SELECT external_id FROM posts WHERE platform='tiktok' "
                                                         "AND external_id IS NOT NULL")}
        # first, posts that match a clip by caption (works even if you never told ClipBot you posted)
        self.adopt_manual_posts(videos)
        taken |= {r["external_id"] for r in self.db.query("SELECT external_id FROM posts WHERE platform='tiktok' "
                                                          "AND external_id IS NOT NULL")}
        waiting = self.db.query("SELECT p.*, c.hook, c.user_login, m.title AS moment_title, m.why, m.user_name "
                                "FROM posts p LEFT JOIN clips c ON c.id=p.clip_id LEFT JOIN moments m ON m.id=c.moment_id "
                                "WHERE p.platform='tiktok' AND p.status IN ('in_drafts', 'manual') ORDER BY p.sent_at")
        linked: set[int] = set()

        def link(post: dict, v: dict) -> None:
            taken.add(str(v["id"]))
            linked.add(post["id"])
            self.db.update_post(post["id"], status="posted", external_id=str(v["id"]), url=v.get("share_url"),
                                posted_at=iso_from_unix(v["create_time"]), views_latest=int(v.get("view_count") or 0),
                                likes_latest=int(v.get("like_count") or 0), comments_latest=int(v.get("comment_count") or 0),
                                shares_latest=int(v.get("share_count") or 0))
            log.info("Linked TikTok post %s -> %s", post["id"], v.get("share_url"))

        # 1) by what each caption is about (works with captions you wrote yourself)
        for v in sorted(videos, key=lambda v: int(v.get("create_time", 0))):
            if str(v.get("id")) in taken:
                continue
            post = match_clip_to_caption(v.get("video_description") or "", [p for p in waiting if p["id"] not in linked])
            if post:
                link(post, v)
        # 2) by posting time, only when a single post is waiting (several at once could get mixed up)
        left = [p for p in waiting if p["id"] not in linked]
        if len(left) == 1:
            sent = _ts(left[0]["sent_at"])
            v = match_post(sent.timestamp(), videos, taken) if sent else None
            if v:
                link(left[0], v)

    def _remind(self) -> None:
        """Remind you to submit each posted link to its campaign (once when posted, once more after 24h)."""
        rows = self.db.query("SELECT p.*, c.name AS campaign_name, c.url AS campaign_url FROM posts p "
                             "LEFT JOIN campaigns c ON c.id=p.campaign_id "
                             "WHERE p.status='posted' AND p.submitted=0 AND p.url IS NOT NULL AND p.campaign_id IS NOT NULL")
        now = utcnow()
        for r in rows:
            last = _ts(r.get("reminded_at"))
            if last and now - last < timedelta(hours=24):
                continue
            key = f"submit:{r['id']}:{'2' if last else '1'}"
            if last and self.db.alert_exists(key):
                continue
            sent = self.notifier.alert(key, "campaign", f"📝 Submit your {r['platform']} post to {r['campaign_name']}",
                                       f"Post: {r['url']}\nSubmit it on the campaign page, then click **Mark submitted** "
                                       f"in the dashboard (📈 Posts).", r.get("campaign_url"), bypass_limit=True)
            if sent or self.db.alert_exists(key):
                self.db.update_post(r["id"], reminded_at=iso())
