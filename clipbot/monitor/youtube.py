"""YouTube Live discovery via the official YouTube Data API v3 (API key, public data only).

Quota (default 10,000 units/day): search.list costs 100 units, videos.list 1 unit.
So ClipBot runs a few searches every `youtube.discovery_minutes` (default 90 min):
4 searches x 16 runs/day = 6,400 units, leaving room for Phase 4 uploads.
Discovery only: YouTube streams show up in Discover and as planets. Moment detection (chat spikes,
clips) is Twitch-only for now, because reading YouTube live chat costs quota on every poll.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from clipbot.http import HttpClient

log = logging.getLogger(__name__)
API = "https://www.googleapis.com/youtube/v3"


@dataclass
class YouTubeStream:
    video_id: str
    channel_id: str
    channel_name: str
    title: str
    viewers: int
    started_at: str
    thumbnail_url: str

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


class YouTubeError(Exception):
    pass


class YouTubeLive:
    def __init__(self, http: HttpClient, api_key: str):
        if not api_key:
            raise YouTubeError("YOUTUBE_API_KEY missing from .env")
        self.http, self.key = http, api_key

    def _get(self, path: str, params: dict) -> dict:
        r = self.http.get(API + path, params={**params, "key": self.key})
        body = r.json() if r.content else {}
        if r.status_code != 200:
            msg = ((body.get("error") or {}).get("message") or r.text[:200])
            raise YouTubeError(f"YouTube {path} -> HTTP {r.status_code}: {msg}")
        return body

    def search_live(self, queries: list[str], per_query: int = 25, region: str = "US") -> list[YouTubeStream]:
        ids: list[str] = []
        for q in queries:
            res = self._get("/search", {"part": "snippet", "type": "video", "eventType": "live", "order": "viewCount",
                                        "maxResults": per_query, "q": q, "regionCode": region, "relevanceLanguage": "en"})
            for it in res.get("items", []):
                vid = (it.get("id") or {}).get("videoId")
                if vid and vid not in ids:
                    ids.append(vid)
        out: list[YouTubeStream] = []
        for i in range(0, len(ids), 50):
            res = self._get("/videos", {"part": "snippet,liveStreamingDetails", "id": ",".join(ids[i:i + 50])})
            for v in res.get("items", []):
                live = v.get("liveStreamingDetails") or {}
                if "concurrentViewers" not in live or live.get("actualEndTime"):
                    continue
                sn = v.get("snippet") or {}
                thumbs = sn.get("thumbnails") or {}
                out.append(YouTubeStream(
                    video_id=v["id"], channel_id=sn.get("channelId", ""), channel_name=sn.get("channelTitle", ""),
                    title=sn.get("title", ""), viewers=int(live.get("concurrentViewers") or 0),
                    started_at=live.get("actualStartTime", ""),
                    thumbnail_url=(thumbs.get("medium") or thumbs.get("default") or {}).get("url", "")))
        return sorted(out, key=lambda s: -s.viewers)
