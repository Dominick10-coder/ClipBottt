"""Notifier: dedupes by key, caps alerts per hour, sends to Discord + Windows toast."""
from __future__ import annotations

import logging
from datetime import timedelta

from clipbot.db import DB, utcnow
from clipbot.http import HttpClient
from clipbot.notify.discord import send_discord
from clipbot.notify.toast import send_toast

log = logging.getLogger(__name__)

# Solar palette: corona gold, flare orange, ember red, dawn amber, eclipse plum
COLORS = {"campaign": 0xFFC83D, "low_budget": 0xFFB347, "live": 0xFF9A1F,
          "sports": 0xFF5E0E, "big_stream": 0xFF4D2E, "info": 0xFFD36B, "error": 0x6B5D73}


class Notifier:
    def __init__(self, db: DB, http: HttpClient, webhook_url: str, discord: bool = True,
                 toast: bool = True, max_per_hour: int = 12, dry_run: bool = False):
        self.db, self.http = db, http
        self.webhook_url = webhook_url
        self.discord_on, self.toast_on = discord and bool(webhook_url), toast
        self.max_per_hour = max_per_hour
        self.dry_run = dry_run
        self.printed: list[str] = []

    def alert(self, key: str, kind: str, title: str, body: str, url: str | None = None,
              image: str | None = None, bypass_limit: bool = False) -> bool:
        """Send once per key. Returns True if sent now."""
        if self.db.alert_exists(key):
            return False
        hour_ago = utcnow() - timedelta(hours=1)
        if not bypass_limit and len(self.db.alerts_sent_since(hour_ago)) >= self.max_per_hour:
            log.info("Alert held back (hourly cap): %s", title)
            self.db.record_alert(key, kind, title, suppressed=True)
            return False

        if self.dry_run:
            line = f"[{kind}] {title} | {body.splitlines()[0] if body else ''} | {url or ''}"
            self.printed.append(line)
            log.info("DRY RUN alert: %s", line)
            self.db.record_alert(key, kind, title)
            return True

        ok_discord = send_discord(self.http, self.webhook_url, title, body, url,
                                  COLORS.get(kind, 0x5865F2), image) if self.discord_on else False
        ok_toast = send_toast(title, body, url) if self.toast_on else False
        if ok_discord or ok_toast or not (self.discord_on or self.toast_on):
            self.db.record_alert(key, kind, title)
            log.info("Alert sent [%s]: %s", kind, title)
            return True
        log.warning("Alert not delivered, will retry next cycle: %s", title)
        return False

    def flush_suppressed_summary(self) -> None:
        """Once per hour, tell the user how many alerts were held back."""
        n = self.db.suppressed_count_since(utcnow() - timedelta(hours=1))
        if n:
            key = "suppressed:" + utcnow().strftime("%Y%m%d%H")
            self.alert(key, "info", f"{n} more ClipBot alerts held back",
                       "You hit the hourly alert cap. Check **Live Now** and **Campaign Tracker** in Obsidian.",
                       bypass_limit=True)
