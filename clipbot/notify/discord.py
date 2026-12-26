"""Discord webhook sender (embeds)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from clipbot.http import HttpClient

log = logging.getLogger(__name__)


def send_discord(http: HttpClient, webhook_url: str, title: str, body: str, url: str | None = None,
                 color: int = 0x5865F2, image: str | None = None) -> bool:
    if not webhook_url:
        return False
    embed = {"title": title[:256], "description": body[:4000], "color": color,
             "timestamp": datetime.now(timezone.utc).isoformat(),
             "footer": {"text": "☀ ClipBot Solar"}}
    if url:
        embed["url"] = url
    if image:
        embed["thumbnail"] = {"url": image}
    try:
        r = http.post(webhook_url, json={"username": "☀ ClipBot Solar", "embeds": [embed]})
    except Exception as e:
        log.warning("Discord send failed: %s", e)
        return False
    if r.status_code in (200, 204):
        return True
    log.warning("Discord webhook -> HTTP %d: %s", r.status_code, r.text[:200])
    return False
