"""ClipBot entry point.

  python -m clipbot              tray app (what runs at Windows login, via pythonw)
  python -m clipbot --once       run one campaign scan + stream check, then exit
  python -m clipbot --once --dry-run   same, but print alerts instead of sending them
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

from clipbot.config import ROOT, load_config

log = logging.getLogger("clipbot")


def setup_logging(console: bool) -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(ROOT / "logs" / "clipbot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")]
    if console and sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def single_instance() -> bool:
    """Windows named mutex so ClipBot can't run twice."""
    if os.name != "nt":
        return True
    ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\ClipBotSingleInstance")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def run_once(dry_run: bool) -> None:
    from clipbot.db import DB
    from clipbot.engine import Engine
    cfg = load_config()
    db = None
    if dry_run:  # separate DB + notes folder so a test run never touches real state or the vault
        test_db = ROOT / "data" / "dryrun.db"
        for suffix in ("", "-wal", "-shm"):
            (test_db.parent / (test_db.name + suffix)).unlink(missing_ok=True)
        db = DB(test_db)
        cfg.vault_dir = ROOT / "data" / "dryrun_notes"
    eng = Engine(cfg, db=db, dry_run=dry_run)
    eng.run_all_once()
    print("\nStatus:", eng.status)
    if dry_run:
        print(f"\n{len(eng.notifier.printed)} alerts (dry run, not sent):")
        for line in eng.notifier.printed:
            print("  ", line)
    print("\nNotes written to:", eng.cfg.vault_dir)


def make_icon(paused: bool = False):
    """Tray icon: a sun with rays. Paused = eclipse (dark moon over a dim corona)."""
    import math
    from PIL import Image, ImageDraw
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = size / 2
    ray = (255, 154, 31, 255) if not paused else (150, 120, 90, 255)
    for i in range(12):
        a = i * math.pi / 6
        r1, r2 = 21, 30 if i % 2 == 0 else 27
        d.line([(c + r1 * math.cos(a), c + r1 * math.sin(a)), (c + r2 * math.cos(a), c + r2 * math.sin(a))],
               fill=ray, width=4)
    if paused:
        d.ellipse((c - 17, c - 17, c + 17, c + 17), fill=(255, 196, 90, 255))
        d.ellipse((c - 15, c - 15, c + 15, c + 15), fill=(40, 30, 50, 255))      # the moon
    else:
        for r, col in ((18, (255, 106, 0, 255)), (15, (255, 164, 27, 255)), (10, (255, 216, 74, 255)), (5, (255, 247, 194, 255))):
            d.ellipse((c - r, c - r, c + r, c + r), fill=col)
    return img


def build_scheduler(eng, cfg):
    """Repeating jobs. Don't pass next_run_time=None: in APScheduler that adds the job PAUSED.
    The first run happens via run_all_once at startup; these fire on their interval after that."""
    from apscheduler.schedulers.background import BackgroundScheduler
    sched = BackgroundScheduler(job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 600})
    sch = cfg.schedule
    mc = cfg.raw.get("moments", {}) or {}
    sched.add_job(eng.run_campaign_scan, "interval", minutes=sch.get("campaign_scan_minutes", 120), id="campaigns")
    sched.add_job(eng.run_stream_check, "interval", minutes=sch.get("stream_check_minutes", 5), id="streams")
    sched.add_job(eng.run_clip_poll, "interval", minutes=mc.get("clips_poll_minutes", 15), id="clips")
    sched.add_job(eng.run_moment_processing, "interval", minutes=mc.get("process_every_minutes", 2), id="moments")
    sched.add_job(eng.run_post_tracking, "interval", minutes=(cfg.raw.get("poster", {}) or {}).get("track_every_minutes", 10),
                  id="posts")
    sched.add_job(eng.run_youtube_discovery, "interval",
                  minutes=(cfg.raw.get("youtube", {}) or {}).get("discovery_minutes", 90), id="youtube")
    rc = cfg.raw.get("reports", {}) or {}
    hh, mm = (str(rc.get("daily_time", "04:00")).split(":") + ["0"])[:2]
    # if the PC was asleep at report time, send it when it wakes (up to 12h late)
    sched.add_job(eng.run_daily_report, "cron", hour=int(hh), minute=int(mm), id="report",
                  misfire_grace_time=12 * 3600, coalesce=True)
    return sched


def run_tray() -> None:
    import pystray
    from apscheduler.schedulers.background import BackgroundScheduler
    from clipbot.engine import Engine

    cfg = load_config()
    eng = Engine(cfg)
    sched = build_scheduler(eng, cfg)
    mc = cfg.raw.get("moments", {}) or {}
    sched.start()
    eng.moments.start()
    eng.renderer.start()
    from clipbot.keepawake import KeepAwake
    awake = KeepAwake((cfg.raw.get("power", {}) or {}).get("keep_awake", "plugged_in"))
    awake.start()
    eng.poster.start()
    from clipbot.dashboard.app import start_dashboard
    port = int(mc.get("dashboard_port", 8765))
    try:
        start_dashboard(eng, port)
    except Exception:
        log.exception("Dashboard failed to start")
    # first run in the background right away: campaigns first so streams can link to them,
    # then the first clip poll (moment processing picks them up on its 2-minute timer)
    def first_run():
        eng.run_all_once()
        eng.run_youtube_discovery()
        eng.run_clip_poll()
    eng.sched = sched
    eng.pause_listeners = []
    was_paused = eng.paused
    if was_paused:
        eng.set_paused(True)              # paused before the restart: stay paused
    else:
        threading.Thread(target=first_run, daemon=True).start()

    def status_text(_item=None) -> str:
        if eng.paused:
            return "ClipBot: paused"
        return f"Campaigns: {eng.status.get('campaigns', '…')} | Streams: {eng.status.get('streams', '…')}"[:120]

    def toggle_pause(_icon, _item):
        eng.set_paused(not eng.paused)

    def scan_now(_icon, _item):
        threading.Thread(target=eng.run_all_once, daemon=True).start()

    def open_notes(_icon, _item):
        cfg.vault_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(cfg.vault_dir)

    def open_dashboard(_icon, _item):
        import webbrowser
        webbrowser.open(f"http://localhost:{port}")

    def open_log(_icon, _item):
        os.startfile(ROOT / "logs" / "clipbot.log")

    def quit_app(icon, _item):
        log.info("Quit from tray")
        sched.shutdown(wait=False)
        eng.moments.listener.stop()
        eng.renderer.stop()
        awake.stop()
        eng.poster.stop()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(status_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda _i: "Resume" if eng.paused else "Pause", toggle_pause),
        pystray.MenuItem("Open dashboard", open_dashboard, default=True),
        pystray.MenuItem("Scan now", scan_now),
        pystray.MenuItem("Open notes folder", open_notes),
        pystray.MenuItem("Open log", open_log),
        pystray.MenuItem("Quit", quit_app),
    )
    log.info("ClipBot tray started")
    tray = pystray.Icon("ClipBot", make_icon(eng.paused), "☀ ClipBot Solar", menu)

    def on_pause_change(paused: bool):      # paused/resumed from the tray or the chat assistant
        tray.icon = make_icon(paused)
        tray.update_menu()
        if not paused:
            threading.Thread(target=first_run, daemon=True).start()
    eng.pause_listeners.append(on_pause_change)
    tray.run()


def main() -> None:
    p = argparse.ArgumentParser(prog="clipbot")
    p.add_argument("--once", action="store_true", help="run one scan + check and exit")
    p.add_argument("--dry-run", action="store_true", help="print alerts instead of sending (with --once)")
    args = p.parse_args()
    setup_logging(console=args.once)

    if args.once:
        run_once(args.dry_run)
        return
    if not single_instance():
        log.info("ClipBot is already running; exiting")
        return
    # Survive unexpected crashes of the tray loop: restart a few times, then give up.
    for attempt in range(5):
        try:
            run_tray()
            return
        except Exception:
            log.exception("ClipBot crashed, restarting in 30s (attempt %d/5)", attempt + 1)
            time.sleep(30)


if __name__ == "__main__":
    main()
