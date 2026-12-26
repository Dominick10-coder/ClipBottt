"""Read-only, anonymous Twitch chat (IRC) + message-rate spike detection.

Anonymous login ("justinfan" nick) is Twitch's documented way to read public chat without an account.
ClipBot never sends chat messages.
"""
from __future__ import annotations

import logging
import random
import re
import socket
import ssl
import statistics
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)
HOST, PORT = "irc.chat.twitch.tv", 6697
_PRIVMSG = re.compile(r"^(?:@\S+ )?:(\w+)!\S+ PRIVMSG #(\w+) :(.*)$")
_WORD = re.compile(r"[A-Za-z0-9']+")


@dataclass
class Spike:
    channel: str
    ts: float                 # unix time of the spike
    count: int                # messages in the window
    baseline: float           # typical messages per window
    top_words: list[str]
    sample: list[str]

    @property
    def ratio(self) -> float:
        return self.count / max(self.baseline, 1.0)


class SpikeDetector:
    """Per-channel detector. Pure logic (timestamps are passed in) so it's easy to test."""

    def __init__(self, window: float = 15, baseline_minutes: float = 5, multiplier: float = 3.0,
                 min_messages: int = 25, cooldown: float = 90, warmup: float = 120):
        self.window, self.baseline_span = window, baseline_minutes * 60
        self.multiplier, self.min_messages = multiplier, min_messages
        self.cooldown, self.warmup = cooldown, warmup
        self.msgs: deque[tuple[float, str]] = deque()
        self.first_ts: float | None = None
        self.last_spike = -1e18

    def add(self, ts: float, text: str) -> None:
        if self.first_ts is None:
            self.first_ts = ts
        self.msgs.append((ts, text))

    def _trim(self, now: float) -> None:
        horizon = now - self.window - self.baseline_span
        while self.msgs and self.msgs[0][0] < horizon:
            self.msgs.popleft()

    def baseline(self, now: float) -> float | None:
        """Median messages per window over the baseline period, counting only time we were actually
        listening (otherwise the minutes before joining look like silence and every channel 'spikes').
        None if there isn't enough listening history yet."""
        end = now - self.window
        start = max(end - self.baseline_span, self.first_ts if self.first_ts is not None else end)
        n = int((end - start) // self.window)
        if n < 4:
            return None
        start = end - n * self.window
        counts = [0] * n
        for ts, _ in self.msgs:
            if start <= ts < end:
                counts[min(n - 1, int((ts - start) // self.window))] += 1
        return float(statistics.median(counts))

    def check(self, now: float, channel: str = "") -> Spike | None:
        self._trim(now)
        if self.first_ts is None or now - self.first_ts < self.warmup or now - self.last_spike < self.cooldown:
            return None
        current = [t for ts, t in self.msgs if ts > now - self.window]
        base = self.baseline(now)
        if base is None or len(current) < max(self.min_messages, self.multiplier * max(base, 1.0)):
            return None
        self.last_spike = now
        words = Counter(w.lower() for t in current for w in _WORD.findall(t))
        return Spike(channel=channel, ts=now, count=len(current), baseline=base,
                     top_words=[w for w, _ in words.most_common(6)],
                     sample=random.sample(current, min(8, len(current))))


class ChatListener(threading.Thread):
    """One anonymous IRC connection, joins/parts channels as streams go live/offline."""

    def __init__(self, on_spike: Callable[[Spike], None], detector_kwargs: dict | None = None):
        super().__init__(daemon=True, name="chat-listener")
        self.on_spike = on_spike
        self.detector_kwargs = detector_kwargs or {}
        self.wanted: set[str] = set()
        self.joined: set[str] = set()
        self.detectors: dict[str, SpikeDetector] = {}
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self.sock: ssl.SSLSocket | None = None

    def set_channels(self, channels: set[str]) -> None:
        with self._lock:
            self.wanted = {c.lower() for c in channels}

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        backoff = 2
        while not self._halt.is_set():
            try:
                self._session()
                backoff = 2
            except Exception as e:
                log.warning("Chat connection dropped (%s); reconnecting in %ds", e, backoff)
            self.joined.clear()
            self._halt.wait(backoff)
            backoff = min(backoff * 2, 60)

    def _send(self, line: str) -> None:
        assert self.sock
        self.sock.sendall((line + "\r\n").encode("utf-8"))

    def _session(self) -> None:
        raw = socket.create_connection((HOST, PORT), timeout=15)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        self.sock.settimeout(1.0)
        self._send(f"NICK justinfan{random.randint(10000, 99999)}")
        log.info("Chat: connected anonymously")
        buf, last_check, last_rx = "", 0.0, time.time()
        while not self._halt.is_set():
            self._sync_channels()
            try:
                data = self.sock.recv(65536)
                if not data:
                    raise ConnectionError("server closed connection")
                last_rx = time.time()
                buf += data.decode("utf-8", errors="replace")
                *lines, buf = buf.split("\r\n")
                for line in lines:
                    self._handle(line)
            except (socket.timeout, TimeoutError):
                if time.time() - last_rx > 360:
                    raise ConnectionError("no data for 6 minutes")
            now = time.time()
            if now - last_check >= 5:
                last_check = now
                for ch, det in list(self.detectors.items()):
                    spike = det.check(now, ch)
                    if spike:
                        log.info("Chat spike #%s: %d msgs vs baseline %.1f", ch, spike.count, spike.baseline)
                        try:
                            self.on_spike(spike)
                        except Exception:
                            log.exception("on_spike handler failed")

    def _sync_channels(self) -> None:
        with self._lock:
            wanted = set(self.wanted)
        for ch in sorted(wanted - self.joined)[:15]:       # stay well under JOIN rate limits
            self._send(f"JOIN #{ch}")
            self.joined.add(ch)
            self.detectors[ch] = SpikeDetector(**self.detector_kwargs)
            log.info("Chat: joined #%s", ch)
        for ch in self.joined - wanted:
            self._send(f"PART #{ch}")
            self.joined.discard(ch)
            self.detectors.pop(ch, None)
            log.info("Chat: left #%s", ch)

    def _handle(self, line: str) -> None:
        if line.startswith("PING"):
            self._send("PONG" + line[4:])
            return
        m = _PRIVMSG.match(line)
        if m:
            det = self.detectors.get(m.group(2).lower())
            if det:
                det.add(time.time(), m.group(3))
