"""TikTok: Content Posting API "Upload" (sends the video to your TikTok inbox/drafts; YOU post it in the app)
plus the Display API to find the public post afterwards and read its views.

Per TikTok's docs (checked 2026-12-02):
- Login Kit for desktop: PKCE required, and the code challenge is the HEX-encoded SHA-256 of the verifier.
  Redirect URI must be registered and be localhost/127.0.0.1 with a port: http://localhost:3455/callback/
- Access token ~2h, refresh token ~180 days; each refresh returns a NEW refresh token.
- Upload init: POST /v2/post/publish/inbox/video/init/  (scope video.upload), 6 requests/min per token.
  Chunks 5-64 MB (last up to 128 MB); files under 5 MB go as one chunk. PUT each chunk to upload_url with
  Content-Range. upload_url valid for 1 hour.
- "There may be at most 5 pending shares within any 24-hour period" (drafts you haven't posted yet).
- Display API video/list returns the user's PUBLIC posts (scope video.list), max 20 per page.
Not verified from the docs (page returned 403): the token endpoint path. Using TikTok's v2 token endpoint
below; if sign-in fails at the token step, that's the first thing to check.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from clipbot.poster.base import Platform, PostError, PublishResult, load_token, save_token, wait_for_callback

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"          # unverified (doc page 403'd)
API = "https://open.tiktokapis.com/v2"
PORT, CB_PATH = 3455, "/callback/"
REDIRECT = f"http://localhost:{PORT}{CB_PATH}"
DEFAULT_SCOPES = ["video.upload"]          # add "video.list" in config.yaml if your app gets it (view counts)
MB = 1_000_000                       # TikTok's examples use decimal bytes
MIN_CHUNK, MAX_CHUNK = 5 * MB, 64 * MB
PENDING_LIMIT = 5


def pkce_pair() -> tuple[str, str]:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    verifier = "".join(secrets.choice(alphabet) for _ in range(64))
    return verifier, hashlib.sha256(verifier.encode()).hexdigest()      # hex, per TikTok's desktop docs


def plan_chunks(size: int, chunk: int = 10 * MB) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) following TikTok's rules."""
    if size <= 0:
        raise PostError("Empty video file")
    if size < MIN_CHUNK or size <= MAX_CHUNK:
        return size, 1
    chunk = max(MIN_CHUNK, min(chunk, MAX_CHUNK))
    return chunk, size // chunk          # the last chunk absorbs the remainder (up to 128 MB)


def chunk_ranges(size: int, chunk_size: int, count: int) -> list[tuple[int, int]]:
    ranges = [(i * chunk_size, (i + 1) * chunk_size - 1) for i in range(count)]
    ranges[-1] = (ranges[-1][0], size - 1)
    return ranges


def match_post(sent_at: float, videos: list[dict], taken: set[str]) -> dict | None:
    """The first public video created at/after we sent the draft that isn't linked to another post yet."""
    cands = [v for v in videos if str(v.get("id")) not in taken and int(v.get("create_time", 0)) >= sent_at - 120]
    return min(cands, key=lambda v: int(v["create_time"])) if cands else None


class TikTok(Platform):
    name, label = "tiktok", "TikTok"

    @property
    def scopes(self) -> list[str]:
        return list((self.cfg.raw.get("poster", {}) or {}).get("tiktok_scopes") or DEFAULT_SCOPES)

    @property
    def redirect(self) -> tuple[str, int, str]:
        """(redirect_uri, port, path). Must match the Login Kit redirect URI in your TikTok app exactly."""
        from urllib.parse import urlsplit
        uri = (self.cfg.raw.get("poster", {}) or {}).get("tiktok_redirect_uri") or REDIRECT
        u = urlsplit(uri)
        return uri, u.port or PORT, u.path or "/"

    def can_read_videos(self) -> bool:
        """True if the connected token includes video.list (needed to find posts and read views)."""
        tok = load_token(self.name) or {}
        return "video.list" in (tok.get("scope") or "")

    def configured(self) -> tuple[bool, str]:
        if self.cfg.secret("TIKTOK_CLIENT_KEY") and self.cfg.secret("TIKTOK_CLIENT_SECRET"):
            return True, ""
        return False, "Add TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET to .env (from your TikTok developer app)"

    # ---------------- auth ----------------
    def connect(self) -> None:
        ok, why = self.configured()
        if not ok:
            raise PostError(why)
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(16)
        redirect_uri, port, path = self.redirect
        url = AUTH_URL + "?" + urlencode({
            "client_key": self.cfg.secret("TIKTOK_CLIENT_KEY"), "scope": ",".join(self.scopes), "response_type": "code",
            "redirect_uri": redirect_uri, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
        cb = wait_for_callback(port, path, url)
        if cb.get("state") != state:
            raise PostError("Sign-in state mismatch; try again")
        tok = self._token_request({"code": cb["code"], "grant_type": "authorization_code",
                                   "redirect_uri": redirect_uri, "code_verifier": verifier})
        save_token(self.name, tok)
        if "user.info.basic" not in (tok.get("scope") or ""):
            return
        try:
            info = self._api("GET", "/user/info/?fields=open_id,display_name")   # username needs user.info.profile
            tok["account_name"] = (info.get("data", {}).get("user", {}) or {}).get("display_name", "")
            save_token(self.name, tok)
        except PostError:
            pass

    def _token_request(self, fields: dict) -> dict:
        r = self.http.post(TOKEN_URL, data={"client_key": self.cfg.secret("TIKTOK_CLIENT_KEY"),
                                            "client_secret": self.cfg.secret("TIKTOK_CLIENT_SECRET"), **fields},
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        body = r.json() if r.content else {}
        if r.status_code != 200 or "access_token" not in body:
            raise PostError(f"TikTok token request failed ({r.status_code}): "
                            f"{body.get('error_description') or body.get('error') or r.text[:200]}")
        now = time.time()
        old = load_token(self.name) or {}
        return {**old, "access_token": body["access_token"], "refresh_token": body.get("refresh_token"),
                "open_id": body.get("open_id"), "scope": body.get("scope"),
                "expires_at": now + float(body.get("expires_in", 7200)),
                "refresh_expires_at": now + float(body.get("refresh_expires_in", 15552000))}

    def _access_token(self) -> str:
        with self._lock:
            tok = load_token(self.name)
            if not tok:
                raise PostError("TikTok isn't connected")
            if time.time() > tok.get("expires_at", 0) - 300:
                if time.time() > tok.get("refresh_expires_at", 0):
                    raise PostError("TikTok sign-in expired; reconnect in the dashboard")
                tok = self._token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
                save_token(self.name, tok)      # new refresh token every time
            return tok["access_token"]

    def _api(self, method: str, path: str, json_body: dict | None = None) -> dict:
        r = self.http.request(method, API + path, json=json_body,
                              headers={"Authorization": f"Bearer {self._access_token()}",
                                       "Content-Type": "application/json; charset=UTF-8"})
        body = r.json() if r.content else {}
        err = body.get("error") or {}
        if r.status_code >= 400 or (err.get("code") not in (None, "ok")):
            raise PostError(f"TikTok {path} failed ({r.status_code}): {err.get('code')}: {err.get('message', '')}")
        return body

    # ---------------- posting ----------------
    def publish(self, video: Path, title: str, caption: str) -> PublishResult:
        size = video.stat().st_size
        chunk_size, count = plan_chunks(size)
        init = self._api("POST", "/post/publish/inbox/video/init/", {"source_info": {
            "source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk_size, "total_chunk_count": count}})
        data = init.get("data", {})
        upload_url, publish_id = data.get("upload_url"), data.get("publish_id")
        if not upload_url:
            raise PostError("TikTok didn't return an upload URL")
        with video.open("rb") as f:
            for first, last in chunk_ranges(size, chunk_size, count):
                f.seek(first)
                part = f.read(last - first + 1)
                r = self.http.request("PUT", upload_url, content=part, headers={
                    "Content-Type": "video/mp4", "Content-Length": str(len(part)),
                    "Content-Range": f"bytes {first}-{last}/{size}"})
                if r.status_code not in (201, 206):
                    raise PostError(f"TikTok chunk upload failed ({r.status_code}): {r.text[:200]}")
        return PublishResult("in_drafts", external_id=None, url=None, publish_id=publish_id,
                             note=f"publish_id {publish_id}. Open TikTok, tap the inbox notification, paste the "
                                  f"caption and post it publicly.")

    def upload_status(self, publish_id: str) -> tuple[str, str]:
        """(status, fail_reason) for an upload. TikTok's doc page for this endpoint was unreadable (403),
        so field names follow TikTok's published API reference as commonly used; unknown shapes return ('', '')."""
        res = self._api("POST", "/post/publish/status/fetch/", {"publish_id": publish_id})
        d = res.get("data", {}) or {}
        return str(d.get("status") or ""), str(d.get("fail_reason") or "")

    # ---------------- views / linking ----------------
    def list_public_videos(self, pages: int = 3) -> list[dict]:
        out, cursor = [], None
        for _ in range(pages):
            body = {"max_count": 20, **({"cursor": cursor} if cursor else {})}
            res = self._api("POST", "/video/list/?fields=id,create_time,share_url,view_count,like_count,"
                                    "comment_count,share_count,video_description", body)
            d = res.get("data", {})
            out += d.get("videos", [])
            if not d.get("has_more"):
                break
            cursor = d.get("cursor")
        return out

    def stats(self, external_ids: list[str]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(external_ids), 20):
            res = self._api("POST", "/video/query/?fields=id,view_count,like_count,comment_count,share_count",
                            {"filters": {"video_ids": external_ids[i:i + 20]}})
            data = res.get("data", {})
            vids = data.get("videos", []) if isinstance(data, dict) else []
            for v in vids:
                out[str(v["id"])] = {"views": int(v.get("view_count") or 0), "likes": int(v.get("like_count") or 0),
                                     "comments": int(v.get("comment_count") or 0),
                                     "shares": int(v.get("share_count") or 0)}
        return out

    def views(self, external_ids: list[str]) -> dict[str, int]:
        return {k: s["views"] for k, s in self.stats(external_ids).items()}


def iso_from_unix(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat(timespec="seconds")
