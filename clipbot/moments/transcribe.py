"""Local speech-to-text with faster-whisper (CPU, int8). The model loads once and is reused."""
from __future__ import annotations

import logging
import threading

import numpy as np

from clipbot.config import ROOT

log = logging.getLogger(__name__)
_model = None
_model_name = None
_lock = threading.Lock()


def _get_model(name: str):
    global _model, _model_name
    if _model is None or _model_name != name:
        from faster_whisper import WhisperModel
        log.info("Loading whisper model %s (first time can take ~30s)", name)
        _model = WhisperModel(name, device="cpu", compute_type="int8", download_root=str(ROOT / "models"))
        _model_name = name
    return _model


def transcribe(audio: np.ndarray, model_name: str = "small.en") -> tuple[list[dict], list[dict]]:
    """Returns (segments, words); times are seconds from the start of `audio`.
    Audio is passed as samples (not a file) because faster-whisper's own file decoder is
    incompatible with the installed PyAV version; ffmpeg does the decoding instead."""
    with _lock:   # one transcription at a time: it's CPU-heavy
        model = _get_model(model_name)
        try:
            segs, _info = model.transcribe(audio, language="en", vad_filter=True, word_timestamps=True)
            segs = list(segs)
        except (IndexError, ValueError) as e:
            # faster-whisper can crash in its silence filter when a clip has almost no speech; retry without it
            log.info("Transcription with silence filter failed (%s); retrying without it", e)
            try:
                segs, _info = model.transcribe(audio, language="en", vad_filter=False, word_timestamps=True)
                segs = list(segs)
            except (IndexError, ValueError):
                segs = []
        segments, words = [], []
        for s in segs:
            segments.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()})
            for w in s.words or []:
                words.append({"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word.strip()})
    return segments, words


def format_transcript(segments: list[dict]) -> str:
    return "\n".join(f"[{s['start']:5.1f}s] {s['text']}" for s in segments) or "(no speech detected)"
