"""Shared pieces for platform connectors: token storage and a one-shot localhost OAuth callback."""
from __future__ import annotations

import json
import logging
import threading
import time
import webbrowser
from abc import ABC, abstractmethod
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from clipbot.config import ROOT

log = logging.getLogger(__name__)
SECRETS = ROOT / "secrets"          # git-ignored; tokens live here, never in config.yaml


class PostError(Exception):
    pass


@dataclass
class PublishResult:
    status: str                     # "posted" | "in_drafts"
    external_id: str | None = None
    url: str | None = None
    note: str = ""
    publish_id: str | None = None


def load_token(name: str) -> dict | None:
    f = SECRETS / f"{name}_token.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except (OSError, ValueError):
        return None


def save_token(name: str, data: dict) -> None:
    SECRETS.mkdir(parents=True, exist_ok=True)
    (SECRETS / f"{name}_token.json").write_text(json.dumps(data, indent=1), encoding="utf-8")


def delete_token(name: str) -> None:
    (SECRETS / f"{name}_token.json").unlink(missing_ok=True)


CALLBACK_PAGE = b"""<!doctype html><meta charset=utf-8><title>ClipBot connected</title>
<body style="font:18px system-ui;background:#140b1f;color:#fff3e0;display:grid;place-items:center;height:100vh;margin:0">
<div style="text-align:center"><div style="font-size:64px">&#9728;</div><h1>ClipBot is connected</h1>
<p>You can close this tab and go back to the dashboard.</p></div></body>"""


def _dual_stack_server(port: int, handler) -> HTTPServer:
    """Listen on localhost for BOTH IPv6 (::1) and IPv4 (127.0.0.1): browsers often resolve
    'localhost' to ::1 first, and an IPv4-only listener then looks like 'site can't be reached'."""
    import socket

    class DualStack(HTTPServer):
        address_family = socket.AF_INET6

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    try:
        return DualStack(("::", port), handler)       # accepts ::1 and 127.0.0.1 (mapped)
    except OSError:
        return HTTPServer(("127.0.0.1", port), handler)


PENDING_URLS: dict[int, str] = {}           # port -> sign-in URL currently waiting
CANCEL: dict[int, threading.Event] = {}


def wait_for_callback(port: int, path: str, open_url: str, timeout: float = 300) -> dict:
    """Open the sign-in page in the browser and wait for the provider to redirect to
    http://localhost:<port><path>. Returns the query parameters."""
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            if u.path.rstrip("/") != path.rstrip("/"):
                self.send_response(404); self.end_headers(); return
            result.update({k: v[0] for k, v in parse_qs(u.query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(CALLBACK_PAGE)

        def log_message(self, *a):
            pass

    server = _dual_stack_server(port, Handler)
    server.timeout = 1
    cancel = CANCEL.setdefault(port, threading.Event())
    cancel.clear()
    PENDING_URLS[port] = open_url
    webbrowser.open(open_url)
    end = time.time() + timeout
    try:
        while not result and time.time() < end and not cancel.is_set():
            server.handle_request()
    finally:
        server.server_close()
        PENDING_URLS.pop(port, None)
    if cancel.is_set() and not result:
        raise PostError("Sign-in cancelled")
    if not result:
        raise PostError("Sign-in timed out (5 minutes)")
    if result.get("error"):
        raise PostError(f"Sign-in failed: {result.get('error_description') or result['error']}")
    return result


class Platform(ABC):
    name: str = "base"
    label: str = "Base"

    def __init__(self, cfg, http):
        self.cfg, self.http = cfg, http
        self._lock = threading.Lock()
        self.connect_error: str | None = None
        self.connecting = False

    @abstractmethod
    def configured(self) -> tuple[bool, str]:
        """(True, '') if the developer app credentials are set up, else (False, what's missing)."""

    def connected(self) -> bool:
        return load_token(self.name) is not None

    def account_name(self) -> str:
        return (load_token(self.name) or {}).get("account_name", "")

    @abstractmethod
    def connect(self) -> None:
        """Interactive sign-in (opens the browser). Blocks until done."""

    def disconnect(self) -> None:
        delete_token(self.name)

    @abstractmethod
    def publish(self, video: Path, title: str, caption: str) -> PublishResult:
        ...

    @abstractmethod
    def views(self, external_ids: list[str]) -> dict[str, int]:
        """Current view counts for this account's posts (missing ids = unknown)."""

    def stats(self, external_ids: list[str]) -> dict[str, dict]:
        """{id: {"views", "likes", "comments", "shares"}}; None = this platform doesn't report it."""
        return {k: {"views": v, "likes": None, "comments": None, "shares": None}
                for k, v in self.views(external_ids).items()}
