"""Windows toast notifications (win11toast). Clicking the toast opens the link."""
from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)


def send_toast(title: str, body: str, url: str | None = None) -> bool:
    try:
        from win11toast import notify
    except Exception as e:  # not on Windows / package missing
        log.debug("toast unavailable: %s", e)
        return False

    def _show():
        try:
            notify(title, body[:250], app_id="ClipBot", on_click=url or None)
        except Exception as e:
            log.warning("Toast failed: %s", e)

    threading.Thread(target=_show, daemon=True).start()
    return True
