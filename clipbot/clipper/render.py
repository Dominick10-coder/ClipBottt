"""Rendering: reads the exact VOD section straight from Twitch's HLS stream with ffmpeg (frame-accurate
seek), reframes to 9:16, burns in captions + hook, writes an MP4. One render at a time (CPU-heavy)."""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from clipbot import compliance
from clipbot.clipper.captions import build_ass, realign, words_in_range
from clipbot.clipper.layout import caption_y, check_layout_allowed, filter_graph, hook_y
from clipbot.config import ROOT, Config
from clipbot.db import DB, iso
from clipbot.moments.media import MediaError, find_ffmpeg

log = logging.getLogger(__name__)
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
FORMAT = "1080p60/1080p30/1080p/720p60/720p30/best[height<=1080]"
_url_cache: dict[str, tuple[float, str]] = {}


def stream_url(video_id: str) -> str:
    """Direct HLS URL of a VOD (cached 20 min; Twitch's signed URLs expire)."""
    hit = _url_cache.get(video_id)
    if hit and time.time() - hit[0] < 1200:
        return hit[1]
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", FORMAT, "-g",
                        f"https://www.twitch.tv/videos/{video_id}"],
                       capture_output=True, text=True, timeout=90, creationflags=_NO_WINDOW)
    url = (r.stdout or "").strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
    if not url:
        raise MediaError(f"Couldn't get the VOD stream: {(r.stderr or '').strip()[-200:]}")
    _url_cache[video_id] = (time.time(), url)
    return url


def grab_frame(video_id: str, at: float, out: Path, ffmpeg: str) -> Path:
    """One still frame (for drawing the facecam box)."""
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{max(0, at):.2f}", "-i", stream_url(video_id),
                        "-frames:v", "1", "-q:v", "3", str(out)],
                       capture_output=True, text=True, timeout=90, creationflags=_NO_WINDOW)
    if r.returncode != 0 or not out.exists():
        raise MediaError(f"Frame grab failed: {r.stderr.strip()[-200:]}")
    return out


def clip_words(moment: dict, start: float, end: float, captions_text: str | None) -> list[dict]:
    words = json.loads(moment.get("words_json") or "[]")
    ws = words_in_range(words, float(moment.get("segment_start") or 0), start, end)
    if captions_text is not None and captions_text.strip() != " ".join(w["word"] for w in ws).strip():
        ws = realign(ws, captions_text)
    return ws


class SkipClip(Exception):
    """Not worth rendering (e.g. no face on screen); not an error."""


class Renderer(threading.Thread):
    """Polls the clips table for queued renders and processes them one by one."""

    def __init__(self, cfg: Config, db: DB, on_done=None):
        super().__init__(daemon=True, name="renderer")
        self.cfg, self.db, self.on_done = cfg, db, on_done
        cc = cfg.raw.get("clipper", {}) or {}
        self.out_dir = Path(cc.get("output_dir") or ROOT / "clips")
        self.hook_seconds = float(cc.get("hook_seconds", 4))
        self.crf = int(cc.get("crf", 17))
        self.preset = cc.get("preset", "slow")
        self.fps = int(cc.get("fps", 60))
        self.work = ROOT / "cache" / "render"
        self._halt = threading.Event()
        self.hold = False          # True while ClipBot is paused: finish nothing new

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        # anything interrupted by a restart goes back in the queue
        self.db.execute("UPDATE clips SET status='queued' WHERE status='rendering'")
        while not self._halt.is_set():
            if self.hold:
                self._halt.wait(5)
                continue
            job = self.db.next_queued_clip()
            if not job:
                self._halt.wait(5)
                continue
            try:
                self.render(job)
            except SkipClip as e:
                log.info("Skipped clip %s: %s", job["id"], e)
                self.db.update_clip(job["id"], status="skipped", error=str(e), finished_at=iso())
            except Exception as e:
                log.exception("Render %s failed", job["id"])
                self.db.update_clip(job["id"], status="failed", error=str(e)[:400], finished_at=iso())

    def _box_for_clip(self, m: dict, job: dict, start: float, end: float, saved: dict | None, layout: str,
                      ffmpeg: str) -> tuple[dict, str]:
        """Where is the face in THIS clip? Use the saved box if the face is inside it, otherwise a box built
        from the detected face. Full-screen camera -> face-only layout. No face at all -> skip auto clips."""
        from clipbot.clipper.facecam import MODEL, face_square, face_to_box, faces_in, pick_camera_face
        if not MODEL.exists():
            if not saved:
                raise MediaError("No facecam box and the face model is missing")
            return saved, layout
        frames = []
        # 5 looks: the cam face is in nearly every frame, faces in a broadcast or game come and go
        for frac in (0.1, 0.3, 0.5, 0.7, 0.9):
            t = start + (end - start) * frac
            try:
                p = grab_frame(m["video_id"], t, ROOT / "cache" / "frames" / f"{m['video_id']}_{int(t)}.jpg", ffmpeg)
                frames.append(faces_in(p))
            except Exception as e:
                log.info("Frame check at %.0fs failed: %s", t, e)
        face = pick_camera_face(frames, prefer=saved) if any(frames) else None
        if not face:
            if job.get("auto"):
                raise SkipClip("No streamer face on screen in this moment (gameplay or menu only)")
            if not saved:
                raise MediaError("No face found in this moment. Draw the facecam box in the clip studio.")
            return saved, layout                       # you chose it by hand: trust it
        inside = saved and saved["x"] <= face["cx"] <= saved["x"] + saved["w"] and \
            saved["y"] <= face["cy"] <= saved["y"] + saved["h"] and face["h"] >= saved["h"] * 0.15
        box = saved if inside else face_to_box(face)
        if face["h"] > 0.28 and layout == "stacked":   # full-screen camera: there's no gameplay to stack
            layout = "facecam"
        if layout == "facecam" and not (inside and not saved.get("auto")):
            # Face-only: a square around THIS clip's face. A wide auto box got center-cropped to a square,
            # cutting off a streamer whose cam sits at the screen edge and showing the broadcast beside them.
            # A box you drew yourself is still used as drawn.
            box = face_square(face)
            log.info("Clip %s: face-only box around the face: %s", job["id"], box)
            return box, layout
        if not inside:
            log.info("Clip %s: face not in the saved box, using the box found in this clip: %s", job["id"], box)
        return box, layout

    def _content_for_clip(self, m: dict, job: dict, start: float, end: float, ffmpeg: str) -> dict | None:
        """Where the real picture is in this clip and whether it's vertical. None = couldn't tell (render as
        a normal widescreen stream)."""
        from clipbot.clipper.shape import content_box
        frames = []
        for frac in (0.2, 0.5, 0.8):
            t = start + (end - start) * frac
            try:
                frames.append(grab_frame(m["video_id"], t, ROOT / "cache" / "frames" / f"{m['video_id']}_{int(t)}.jpg",
                                         ffmpeg))
            except Exception as e:
                log.info("Frame check at %.0fs failed: %s", t, e)
        try:
            c = content_box(frames) if frames else None
        except Exception as e:
            log.info("Shape check failed: %s", e)
            return None
        if c:
            log.info("Clip %s: %s picture (%.2f:1) at %s", job["id"], c["orientation"], c["aspect"],
                     {k: c[k] for k in ("x", "y", "w", "h")})
        return c

    def render(self, job: dict) -> Path:
        m = self.db.get_moment(job["moment_id"])
        if not m or not m.get("video_id"):
            raise MediaError("Moment has no VOD")
        allowed, reason = compliance.check(m["user_login"], self.db, self.cfg, m.get("user_name") or "")
        if not allowed:
            raise MediaError(f"Blocked by compliance gate: {reason}")
        layout = job["layout"]
        sports = bool(m.get("sports_reaction")) or self.db.sports_nearby(m.get("video_id"), m.get("segment_start"),
                                                                       exclude_id=m["id"])
        if sports and layout != "facecam" and job.get("auto"):
            log.info("Clip %s: sports broadcast heard nearby in this VOD, rendering face-only", job["id"])
            layout = "facecam"
        check_layout_allowed(layout, m.get("category") or "", sports)
        box = self.db.kv_get(f"facecam:{m['user_login']}")
        start, end = float(job["start_sec"]), float(job["end_sec"])
        dur = end - start
        if not 3 <= dur <= 180:
            raise MediaError("Clip must be between 3 seconds and 3 minutes")

        self.db.update_clip(job["id"], status="rendering", error=None)
        ffmpeg = find_ffmpeg((self.cfg.raw.get("moments", {}) or {}).get("ffmpeg_path"))
        # Streamers switch scenes (small cam, full-screen cam, gameplay only), so check THIS clip's frames.
        # The centered layout shows the whole stream, so it doesn't need a facecam box.
        content, aspect = None, 16 / 9
        if layout in ("centered", "vertical"):
            # Horizontal or vertical picture? Vertical (phone-shaped) streams fill the screen instead of
            # being shrunk into a strip; black bars around the picture are trimmed either way.
            content = self._content_for_clip(m, job, start, end, ffmpeg)
            if content:
                aspect = content["aspect"]
                layout = "vertical" if content["orientation"] == "vertical" else "centered"
        else:
            box, layout = self._box_for_clip(m, job, start, end, box, layout, ffmpeg)
        zoom = float((self.cfg.raw.get("clipper", {}) or {}).get("centered_zoom", 1.0))
        if layout == "vertical":
            zoom = 1.0
        work = self.work / str(job["id"])
        work.mkdir(parents=True, exist_ok=True)
        words = clip_words(m, start, end, job.get("captions_text"))
        (work / "subs.ass").write_text(build_ass(words, dur, caption_y(layout, zoom, aspect), job.get("hook"),
                                                 self.hook_seconds, hook_y=hook_y(layout, zoom, aspect)),
                                       encoding="utf-8")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        name = f"{datetime.now():%Y-%m-%d_%H%M}_{m['user_login']}_{m['id']}_{job['id']}.mp4"
        out = self.out_dir / name
        cmd = [ffmpeg, "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", stream_url(m["video_id"]),
               "-filter_complex", filter_graph(layout, box, fps=self.fps, zoom=zoom, content=content), "-map", "[v]", "-map", "0:a?",
               "-c:v", "libx264", "-preset", self.preset, "-crf", str(self.crf), "-profile:v", "high", "-level", "4.2",
               "-maxrate", "16M", "-bufsize", "32M", "-g", str(self.fps * 2),
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(out)]
        t0 = time.time()
        r = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=1200, creationflags=_NO_WINDOW)
        if r.returncode != 0 or not out.exists():
            out.unlink(missing_ok=True)
            raise MediaError(f"ffmpeg failed: {r.stderr.strip()[-400:]}")
        self.db.update_clip(job["id"], status="done", output_path=str(out), finished_at=iso(),
                            render_seconds=round(time.time() - t0, 1), layout=layout)
        log.info("Rendered clip %s (%.0fs) in %.0fs -> %s", job["id"], dur, time.time() - t0, out.name)
        if self.on_done:
            try:
                self.on_done(self.db.get_clip(job["id"]), m)
            except Exception:
                log.exception("on_done failed")
        return out
