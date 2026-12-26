"""Claude scoring: Haiku screens every moment; Opus re-scores the ones Haiku rates >= final_threshold.

Spend is estimated from each response's token usage and capped per day (moments.claude.daily_budget_usd).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

import anthropic
from pydantic import BaseModel, Field

from clipbot.db import DB

log = logging.getLogger(__name__)

# $ per 1M tokens (input, output). Thinking tokens bill as output.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-opus-5-5": (4.00, 20.00),
          "claude-sonnet-5-5": (2.00, 10.00)}

SYSTEM = """You are the editor for a TikTok / YouTube Shorts / Reels clipping page that posts short clips \
of big Twitch streamers, especially their reactions to sports (NBA, NFL, 2K, Madden, watch parties).

You get one candidate moment: who was streaming, what the stream was about, the signals that flagged it \
(chat explosion, a viewer-made Twitch clip, a loudness jump) and a timestamped transcript of ~60 seconds of \
stream audio around it. You cannot see the video.

Score 0-100 how likely this makes a clip that performs well as a vertical short:
- 80-100: clear emotional peak (hype, rage, disbelief, a hilarious line) with an obvious setup and payoff, \
understandable in under 30 seconds with no context.
- 50-79: decent moment but needs context, or the payoff is weak.
- 0-49: nothing happens on stream, music or silence, an ad read, sub/raid alerts, chat spamming emotes \
without an on-stream event, or the transcript is unintelligible.
Prefer sports reactions. The clip must center the STREAMER's reaction: if the moment only works by showing \
the actual TV / league game footage, score it lower and say so in `why`.

Also give:
- `why`: one or two sentences.
- `title`: a short internal title for this moment.
- `hooks`: exactly 3 on-screen hook captions (max ~8 words each, no hashtags), each a different angle. \
They must create CURIOSITY, not describe the clip: tease the reaction or the conflict and leave the payoff \
unsaid, so the viewer has to watch to the end (good: "Jynxzi's teammate said THIS mid-round", "Nobody \
expected Kai to do this"; bad: "Jynxzi finds a legendary Tommy gun"). Never give away the punchline. \
Refer to the streamer by name, never by a guessed he/she.
- `best_start_sec` / `best_end_sec`: the best cut in seconds relative to the transcript's 0s, 12-28 seconds long \
(shorter performs better). Start as late as possible: at most a second or two of setup, ideally right as the \
reaction begins, and end right after the payoff.
- `standalone`: true if it makes sense without context.
- `sports_reaction`: true ONLY if the streamer is watching a real sports broadcast on screen (a live TV / \
league game, a sports stream, or official highlights). It decides whether the clip is cropped to the \
streamer's face to keep the broadcast out, so be strict: it is FALSE for sports VIDEO GAMES (Madden, \
NBA 2K, EA College Football, FIFA / EA FC, MLB The Show), for playing or watching sports in person (IRL \
gym, court, stadium), and for just talking about sports."""


class MomentVerdict(BaseModel):
    score: int = Field(description="0-100")
    why: str
    title: str
    hooks: list[str]
    best_start_sec: float
    best_end_sec: float
    standalone: bool
    sports_reaction: bool


@dataclass
class ScoreResult:
    verdict: MomentVerdict | None
    model: str
    cost_usd: float
    error: str | None = None      # "auth" | "credit" | "refusal" | "budget" | other text


class ClaudeScorer:
    def __init__(self, db: DB, api_key: str, screen_model: str = "claude-haiku-5-5",
                 final_model: str = "claude-opus-5-5", final_threshold: int = 70,
                 daily_budget_usd: float = 0.50, credit_usd: float = 5.0, credit_used_before_usd: float = 0.0):
        self.db = db
        self.credit, self.credit_used_before = credit_usd, credit_used_before_usd
        self.client = anthropic.Anthropic(api_key=api_key) if api_key else None
        self.screen_model, self.final_model = screen_model, final_model
        self.final_threshold, self.daily_budget = final_threshold, daily_budget_usd

    # ---- budget ----
    def _spend_key(self) -> str:
        return f"claude_spend:{date.today().isoformat()}"

    def spent_today(self) -> float:
        return float(self.db.kv_get(self._spend_key(), 0.0))

    def spent_total(self) -> float:
        """All Claude spend ClipBot has logged, plus spend from before it started counting."""
        rows = self.db.query("SELECT value FROM kv WHERE key LIKE 'claude_spend:%'")
        return self.credit_used_before + sum(float(r["value"]) for r in rows)

    def _add_spend(self, usd: float) -> None:
        self.db.kv_set(self._spend_key(), round(self.spent_today() + usd, 6))

    @staticmethod
    def cost(model: str, usage) -> float:
        pin, pout = PRICES.get(model, PRICES["claude-opus-5-5"])
        tin = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * 1.25 \
            + (getattr(usage, "cache_read_input_tokens", 0) or 0) * 0.1
        return (tin * pin + (usage.output_tokens or 0) * pout) / 1_000_000

    # ---- calls ----
    def _call(self, model: str, prompt: str) -> ScoreResult:
        if self.client is None:
            return ScoreResult(None, model, 0.0, "auth")
        if self.spent_today() >= self.daily_budget:
            return ScoreResult(None, model, 0.0, "budget")
        common = dict(model=model, system=SYSTEM, messages=[{"role": "user", "content": prompt}],
                      output_format=MomentVerdict)
        try:
            if model.startswith("claude-opus") or model.startswith("claude-sonnet-5-5"):
                # Opus 5.5: thinking is always on; effort sets depth. Server-side fallback if a
                # safety classifier declines (unlikely for this content, but handled).
                resp = self.client.beta.messages.parse(
                    **common, max_tokens=16000, output_config={"effort": "medium"},
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            else:
                resp = self.client.messages.parse(**common, max_tokens=4000, output_config={"effort": "low"})
        except anthropic.AuthenticationError:
            return ScoreResult(None, model, 0.0, "auth")
        except anthropic.PermissionDeniedError as e:
            return ScoreResult(None, model, 0.0, f"permission: {e.message}")
        except anthropic.BadRequestError as e:
            msg = str(e.message).lower()
            return ScoreResult(None, model, 0.0, "credit" if "credit" in msg or "balance" in msg else f"bad request: {e.message}")
        except anthropic.RateLimitError:
            return ScoreResult(None, model, 0.0, "rate limited")
        except anthropic.APIStatusError as e:
            return ScoreResult(None, model, 0.0, f"API error {e.status_code}")
        except anthropic.APIConnectionError:
            return ScoreResult(None, model, 0.0, "network")

        usd = self.cost(model, resp.usage)
        self._add_spend(usd)
        if resp.stop_reason == "refusal":
            return ScoreResult(None, model, usd, "refusal")
        verdict = resp.parsed_output
        if verdict is not None:
            verdict.score = max(0, min(100, int(verdict.score)))
            verdict.hooks = [h.strip() for h in verdict.hooks if h.strip()][:3]
        log.info("Claude %s scored moment %s ($%.4f)", model, verdict.score if verdict else "?", usd)
        return ScoreResult(verdict, model, usd, None if verdict else "unparsed")

    def score(self, prompt: str) -> tuple[ScoreResult, ScoreResult | None]:
        """Screen with the cheap model; escalate to the final model if it looks good."""
        screen = self._call(self.screen_model, prompt)
        if screen.verdict is None or screen.verdict.score < self.final_threshold:
            return screen, None
        return screen, self._call(self.final_model, prompt)


def build_prompt(m: dict, transcript: str, campaign_name: str | None, pronouns: str | None = None) -> str:
    sig = []
    if m.get("chat_count"):
        sig.append(f"- Chat explosion: {m['chat_count']} messages in 15s vs a normal {m.get('chat_baseline') or 0:.0f}. "
                   f"Sample chat: {m.get('chat_sample') or ''}")
    if m.get("clip_id"):
        sig.append(f"- Viewer-made Twitch clip \"{m.get('clip_title') or ''}\" with {m.get('clip_views') or 0} views")
    if m.get("loudness_spike_db"):
        sig.append(f"- Loudness jump: +{m['loudness_spike_db']:.1f} dB above normal")
    who = f"Streamer: {m.get('user_name')}" + (f" (pronouns: {pronouns}; use these in hooks, titles and notes)" if pronouns else "")
    return (f"{who}\nStream title: {m.get('stream_title') or '?'}\n"
            f"Category: {m.get('category') or '?'}\n"
            f"Paid campaign: {campaign_name or 'none'}\n\nSignals:\n" + ("\n".join(sig) or "- none") +
            f"\n\nTranscript ({(m.get('segment_end') or 0) - (m.get('segment_start') or 0):.0f}s of audio):\n{transcript}")
