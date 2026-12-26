"""Twitch Helix API client (official API, app access token / client credentials).

Rate limit: 800 points per minute per app token (each call below = 1 point). A full ClipBot
check uses roughly 10-15 calls every 5 minutes, far under the limit.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from clipbot.http import HttpClient

log = logging.getLogger(__name__)
HELIX = "https://api.twitch.tv/helix"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"


@dataclass
class LiveStream:
    stream_id: str
    user_id: str
    user_login: str
    user_name: str
    title: str
    category: str
    game_id: str
    viewers: int
    started_at: str
    thumbnail_url: str

    @property
    def url(self) -> str:
        return f"https://twitch.tv/{self.user_login}"


class TwitchError(Exception):
    pass


class TwitchClient:
    def __init__(self, http: HttpClient, client_id: str, client_secret: str):
        if not client_id or not client_secret:
            raise TwitchError("TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET missing from .env")
        self.http = http
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._token_expires = 0.0

    # ---- auth ----
    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expires - 300:
            return self._token
        r = self.http.post(TOKEN_URL, data={"client_id": self.client_id,
                                            "client_secret": self.client_secret,
                                            "grant_type": "client_credentials"})
        if r.status_code != 200:
            raise TwitchError(f"Twitch token request failed: HTTP {r.status_code}")
        body = r.json()
        self._token = body["access_token"]
        self._token_expires = time.time() + float(body.get("expires_in", 3600))
        return self._token

    def _helix(self, path: str, params: list[tuple[str, str]]) -> dict:
        for attempt in range(2):
            r = self.http.get(HELIX + path, params=params, headers={
                "Client-Id": self.client_id, "Authorization": f"Bearer {self._get_token()}"})
            if r.status_code == 401 and attempt == 0:   # token revoked/expired early
                self._token = None
                continue
            if r.status_code != 200:
                raise TwitchError(f"Helix {path} -> HTTP {r.status_code}: {r.text[:200]}")
            remaining = r.headers.get("Ratelimit-Remaining")
            if remaining and int(remaining) < 50:
                log.warning("Twitch rate limit low: %s points left", remaining)
            return r.json()
        raise TwitchError("Twitch auth failed twice")

    # ---- lookups ----
    def game_ids(self, names: list[str]) -> dict[str, str]:
        """Category name -> id. Unknown names are skipped (logged)."""
        out: dict[str, str] = {}
        for i in range(0, len(names), 100):
            batch = names[i:i + 100]
            data = self._helix("/games", [("name", n) for n in batch])["data"]
            for g in data:
                out[g["name"]] = g["id"]
        missing = [n for n in names if n not in out]
        if missing:
            log.info("Twitch categories not found (skipped): %s", ", ".join(missing))
        return out

    def users(self, logins: list[str]) -> list[dict]:
        out = []
        logins = [l for l in dict.fromkeys(x.lower() for x in logins) if 0 < len(l) <= 25]
        for i in range(0, len(logins), 100):
            out += self._helix("/users", [("login", l) for l in logins[i:i + 100]])["data"]
        return out

    # ---- streams ----
    def streams_for_users(self, logins: list[str]) -> list[LiveStream]:
        out = []
        logins = list(dict.fromkeys(l.lower() for l in logins if l))
        for i in range(0, len(logins), 100):
            data = self._helix("/streams", [("user_login", l) for l in logins[i:i + 100]]
                               + [("first", "100")])["data"]
            out += [_to_stream(s) for s in data]
        return out

    def top_streams_in_category(self, game_id: str | None, pages: int = 1, min_viewers: int = 0) -> list[LiveStream]:
        """Streams sorted by viewers (game_id=None = all of Twitch). Stops once below min_viewers."""
        out: list[LiveStream] = []
        cursor = None
        for _ in range(max(1, pages)):
            params = ([("game_id", game_id)] if game_id else []) + [("first", "100"), ("type", "live")]
            if cursor:
                params.append(("after", cursor))
            body = self._helix("/streams", params)
            batch = [_to_stream(s) for s in body["data"]]
            out += [s for s in batch if s.viewers >= min_viewers]
            cursor = body.get("pagination", {}).get("cursor")
            if not cursor or not batch or batch[-1].viewers < min_viewers:
                break
        return out


    # ---- clips & VODs (Phase 2) ----
    def clips(self, broadcaster_id: str, started_at: str, first: int = 20) -> list[dict]:
        """Top clips (by views) created since started_at (RFC3339). App token is enough."""
        return self._helix("/clips", [("broadcaster_id", broadcaster_id), ("started_at", started_at),
                                      ("first", str(first))])["data"]

    def archive_videos(self, user_id: str, first: int = 5) -> list[dict]:
        """Past-broadcast VODs, newest first. The live stream's VOD appears here while it's live
        (if the streamer has VODs enabled)."""
        return self._helix("/videos", [("user_id", user_id), ("type", "archive"), ("first", str(first))])["data"]


def _to_stream(s: dict) -> LiveStream:
    return LiveStream(
        stream_id=s["id"], user_id=s.get("user_id", ""), user_login=s["user_login"].lower(), user_name=s["user_name"],
        title=s.get("title", ""), category=s.get("game_name", ""), game_id=s.get("game_id", ""),
        viewers=int(s.get("viewer_count", 0)), started_at=s.get("started_at", ""),
        thumbnail_url=s.get("thumbnail_url", "").replace("{width}", "440").replace("{height}", "248"),
    )
