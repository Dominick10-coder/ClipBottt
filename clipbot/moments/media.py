"""Audio for analysis: download a short audio-only section of a Twitch VOD (yt-dlp), convert to
16 kHz mono PCM (ffmpeg), measure loudness. Only called for streamers that pass the compliance gate.
The audio is deleted right after analysis."""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)
SR = 16000
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0   # don't flash console windows under pythonw


class MediaError(Exception):
    pass


def find_ffmpeg(configured: str | None = None) -> str:
    path = configured or shutil.which("ffmpeg")
    if not path:
        raise MediaError("ffmpeg not found. Install it (winget install Gyan.FFmpeg) or set ffmpeg_path in config.yaml")
    return path


def _run_tree(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    """subprocess.run, but on timeout kill the whole process tree. yt-dlp starts ffmpeg as a child; killing
    only yt-dlp leaves ffmpeg holding the output pipes, and the wait then lasts as long as the download."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=_NO_WINDOW)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, creationflags=_NO_WINDOW)
        else:
            p.kill()
        try:
            p.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        raise MediaError(f"yt-dlp timed out after {timeout:.0f}s")
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def download_vod_audio(video_id: str, start: float, end: float, out_dir: Path, ffmpeg: str) -> Path:
    """Audio-only section [start, end] seconds of https://www.twitch.tv/videos/<id>."""
    if not 0 < end - start <= 900:
        raise MediaError(f"Refusing VOD audio window {start:.0f}-{end:.0f}s (must be 0-15 minutes long)")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = out_dir / f"vod{video_id}_{int(start)}_{int(end)}"
    for old in out_dir.glob(stem.name + ".*"):
        old.unlink(missing_ok=True)
    cmd = [sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "--no-progress",
           "-f", "Audio_Only/audio_only/bestaudio/worst",
           "--download-sections", f"*{max(0, start):.0f}-{end:.0f}",
           "--ffmpeg-location", str(Path(ffmpeg).parent),
           "-o", str(stem) + ".%(ext)s", f"https://www.twitch.tv/videos/{video_id}"]
    r = _run_tree(cmd, timeout=240)
    files = [f for f in out_dir.glob(stem.name + ".*") if f.suffix not in (".part", ".ytdl")]
    if r.returncode != 0 or not files:
        raise MediaError(f"yt-dlp failed ({r.returncode}): {(r.stderr or r.stdout).strip()[-300:]}")
    return files[0]


def to_pcm(src: Path, ffmpeg: str) -> np.ndarray:
    """Decode to 16 kHz mono float32 samples in [-1, 1]."""
    r = subprocess.run([ffmpeg, "-v", "error", "-i", str(src), "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                       capture_output=True, timeout=120, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise MediaError(f"ffmpeg decode failed: {r.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def loudness_spike(audio: np.ndarray, block: float = 0.5, smooth_blocks: int = 4) -> tuple[float, float]:
    """(spike_db, peak_time_s): loudest ~2s stretch vs the clip's median level, in dB."""
    n = int(SR * block)
    k = len(audio) // n
    if k < smooth_blocks + 2:
        return 0.0, 0.0
    rms = np.sqrt((audio[: k * n].reshape(k, n) ** 2).mean(axis=1)) + 1e-9
    db = 20 * np.log10(rms)
    smooth = np.convolve(db, np.ones(smooth_blocks) / smooth_blocks, mode="valid")
    i = int(smooth.argmax())
    return float(max(0.0, smooth[i] - np.median(db))), (i + smooth_blocks / 2) * block
