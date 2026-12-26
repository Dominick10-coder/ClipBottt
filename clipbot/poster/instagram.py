"""Instagram Reels via the Instagram API with **Facebook Login** (the only documented way to upload a file
from this PC; the Instagram-Login route needs the video on a public website).

Per Meta's docs (checked 2026-12-02):
- Needs an Instagram professional (Business/Creator) account linked to a Facebook Page.
- Permissions: instagram_basic, instagram_content_publish, pages_read_engagement (+ pages_show_list to find the
  Page, instagram_manage_insights for views).
- Resumable upload: POST graph.facebook.com/{ver}/{ig-user}/media (media_type=REELS, upload_type=resumable)
  -> POST rupload.facebook.com/ig-api-upload/{ver}/{container} (Authorization: OAuth <token>, offset, file_size)
  -> poll {container}?fields=status_code ("once per minute, for no more than 5 minutes") -> media_publish.
- 100 API-published posts per 24h (another section says 50). Reels 3s-15min, 9:16 recommended.
- Views: {media}/insights?metric=views.
Not stated in the docs / not yet tested (you don't have the accounts yet): whether Meta accepts an
http://localhost redirect for your app, and whether Development mode lets you post to your own account
without App Review. We'll confirm both when you connect.
"""
from __future__ import annotations

import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

from clipbot.poster.base import Platform, PostError, PublishResult, load_token, save_token, wait_for_callback

VER = "v27.0"
GRAPH = f"https://graph.facebook.com/{VER}"
RUPLOAD = f"https://rupload.facebook.com/ig-api-upload/{VER}"
PORT, CB_PATH = 3456, "/callback/"
REDIRECT = f"http://localhost:{PORT}{CB_PATH}"
SCOPES = "instagram_basic,instagram_content_publish,instagram_manage_insights,pages_show_list,pages_read_engagement"


class Instagram(Platform):
    name, label = "instagram", "Instagram Reels"

    def configured(self) -> tuple[bool, str]:
        if self.cfg.secret("META_APP_ID") and self.cfg.secret("META_APP_SECRET"):
            return True, ""
        return False, "Add META_APP_ID and META_APP_SECRET to .env (from your Meta developer app)"

    def connect(self) -> None:
        ok, why = self.configured()
        if not ok:
            raise PostError(why)
        app_id, secret = self.cfg.secret("META_APP_ID"), self.cfg.secret("META_APP_SECRET")
        state = secrets.token_urlsafe(16)
        url = f"https://www.facebook.com/{VER}/dialog/oauth?" + urlencode(
            {"client_id": app_id, "redirect_uri": REDIRECT, "state": state, "scope": SCOPES, "response_type": "code"})
        cb = wait_for_callback(PORT, CB_PATH, url)
        if cb.get("state") != state:
            raise PostError("Sign-in state mismatch; try again")
        short = self._get(f"{GRAPH}/oauth/access_token", {"client_id": app_id, "client_secret": secret,
                                                          "redirect_uri": REDIRECT, "code": cb["code"]})
        long_ = self._get(f"{GRAPH}/oauth/access_token", {"grant_type": "fb_exchange_token", "client_id": app_id,
                                                          "client_secret": secret,
                                                          "fb_exchange_token": short["access_token"]})
        pages = self._get(f"{GRAPH}/me/accounts", {"fields": "id,name,access_token,instagram_business_account",
                                                   "access_token": long_["access_token"]}).get("data", [])
        page = next((p for p in pages if p.get("instagram_business_account")), None)
        if not page:
            raise PostError("No Facebook Page with a linked Instagram professional account was found")
        ig_id = page["instagram_business_account"]["id"]
        ig = self._get(f"{GRAPH}/{ig_id}", {"fields": "username", "access_token": page["access_token"]})
        save_token(self.name, {"page_id": page["id"], "page_name": page.get("name"), "ig_user_id": ig_id,
                               "access_token": page["access_token"], "account_name": "@" + ig.get("username", "")})

    def _get(self, url: str, params: dict) -> dict:
        r = self.http.get(url, params=params)
        body = r.json() if r.content else {}
        if r.status_code >= 400 or "error" in body:
            raise PostError(f"Instagram API error ({r.status_code}): {(body.get('error') or {}).get('message', r.text[:200])}")
        return body

    def _post(self, url: str, data: dict | None = None, **kw) -> dict:
        r = self.http.post(url, data=data, **kw)
        body = r.json() if r.content else {}
        if r.status_code >= 400 or "error" in body:
            raise PostError(f"Instagram API error ({r.status_code}): {(body.get('error') or {}).get('message', r.text[:200])}")
        return body

    def publish(self, video: Path, title: str, caption: str) -> PublishResult:
        tok = load_token(self.name)
        if not tok:
            raise PostError("Instagram isn't connected")
        at, ig = tok["access_token"], tok["ig_user_id"]
        c = self._post(f"{GRAPH}/{ig}/media", {"media_type": "REELS", "upload_type": "resumable",
                                               "caption": caption[:2200], "share_to_feed": "true", "access_token": at})
        cid = c["id"]
        size = video.stat().st_size
        self._post(f"{RUPLOAD}/{cid}", content=video.read_bytes(),
                   headers={"Authorization": f"OAuth {at}", "offset": "0", "file_size": str(size)})
        for _ in range(6):                       # Meta: poll once a minute, max 5 minutes
            st = self._get(f"{GRAPH}/{cid}", {"fields": "status_code", "access_token": at}).get("status_code")
            if st == "FINISHED":
                break
            if st in ("ERROR", "EXPIRED"):
                raise PostError(f"Instagram couldn't process the video ({st})")
            time.sleep(60)
        else:
            raise PostError("Instagram is still processing after 5 minutes; try again later")
        media = self._post(f"{GRAPH}/{ig}/media_publish", {"creation_id": cid, "access_token": at})
        mid = media["id"]
        link = self._get(f"{GRAPH}/{mid}", {"fields": "permalink", "access_token": at}).get("permalink")
        return PublishResult("posted", external_id=mid, url=link)

    def stats(self, external_ids: list[str]) -> dict[str, dict]:
        tok = load_token(self.name) or {}
        out = {}
        for mid in external_ids:
            try:
                d = self._get(f"{GRAPH}/{mid}/insights", {"metric": "views,likes,comments,shares",
                                                          "access_token": tok.get("access_token")})
            except PostError:
                continue          # insights can lag up to 48h; empty means unknown, not 0
            vals = {m.get("name"): int(((m.get("values") or [{}])[0]).get("value") or 0) for m in d.get("data") or []}
            if "views" in vals:
                out[mid] = {"views": vals["views"], "likes": vals.get("likes"), "comments": vals.get("comments"),
                            "shares": vals.get("shares")}
        return out

    def views(self, external_ids: list[str]) -> dict[str, int]:
        return {k: s["views"] for k, s in self.stats(external_ids).items()}
