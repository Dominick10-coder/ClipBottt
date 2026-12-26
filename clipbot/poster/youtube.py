"""YouTube Shorts via the YouTube Data API v3 (official Google client library).

Per Google's docs (checked 2026-12-02): OAuth "Desktop app" client with a localhost redirect;
scope youtube.upload; "Videos uploaded from unverified API projects aren't restricted to private viewing mode";
default quota 100 videos.insert calls/day; videos.list costs 1 unit.
Setup: put the downloaded OAuth client JSON at secrets/youtube_client_secret.json.
Not yet tested against a real channel (you don't have one yet).
"""
from __future__ import annotations

import json
from pathlib import Path

from clipbot.poster.base import SECRETS, Platform, PostError, PublishResult, load_token, save_token

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]
CLIENT_FILE = SECRETS / "youtube_client_secret.json"


class YouTube(Platform):
    name, label = "youtube", "YouTube Shorts"

    def configured(self) -> tuple[bool, str]:
        if CLIENT_FILE.exists():
            return True, ""
        return False, f"Download your OAuth Desktop client JSON from Google Cloud and save it as {CLIENT_FILE}"

    def connect(self) -> None:
        ok, why = self.configured()
        if not ok:
            raise PostError(why)
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=300,
                                      success_message="ClipBot is connected to YouTube. You can close this tab.")
        data = json.loads(creds.to_json())
        try:
            ch = self._client(data).channels().list(part="snippet", mine=True).execute()
            data["account_name"] = ch["items"][0]["snippet"]["title"] if ch.get("items") else ""
        except Exception:
            pass
        save_token(self.name, data)

    def _client(self, data: dict | None = None):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        data = data or load_token(self.name)
        if not data:
            raise PostError("YouTube isn't connected")
        creds = Credentials.from_authorized_user_info(data, SCOPES)
        if not creds.valid and creds.refresh_token:
            creds.refresh(Request())
            save_token(self.name, {**json.loads(creds.to_json()), "account_name": data.get("account_name", "")})
        return build("youtube", "v3", credentials=creds, cache_discovery=False)

    def publish(self, video: Path, title: str, caption: str) -> PublishResult:
        from googleapiclient.http import MediaFileUpload
        body = {"snippet": {"title": title[:100], "description": caption[:5000], "categoryId": "24"},
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
        req = self._client().videos().insert(part="snippet,status", body=body,
                                             media_body=MediaFileUpload(str(video), chunksize=-1, resumable=True,
                                                                        mimetype="video/mp4"))
        resp = None
        while resp is None:
            _status, resp = req.next_chunk()
        vid = resp["id"]
        return PublishResult("posted", external_id=vid, url=f"https://youtube.com/shorts/{vid}")

    def stats(self, external_ids: list[str]) -> dict[str, dict]:
        out = {}
        yt = self._client()
        for i in range(0, len(external_ids), 50):
            res = yt.videos().list(part="statistics", id=",".join(external_ids[i:i + 50])).execute()
            for it in res.get("items", []):
                st = it.get("statistics", {})
                out[it["id"]] = {"views": int(st.get("viewCount", 0)),
                                 "likes": int(st["likeCount"]) if "likeCount" in st else None,   # hidden if owner hides likes
                                 "comments": int(st["commentCount"]) if "commentCount" in st else None,
                                 "shares": None}                                                  # not in the Data API
        return out

    def views(self, external_ids: list[str]) -> dict[str, int]:
        return {k: s["views"] for k, s in self.stats(external_ids).items()}
