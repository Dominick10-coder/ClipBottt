"""Is the stream's picture horizontal or vertical?

Twitch VODs are always delivered as a 16:9 video, but what's *inside* can be a phone-shaped (vertical)
feed with black bars left and right, a 4:3 feed, or the normal full widescreen picture. We look at a few
frames, find the area that isn't black bars, and report its box (fractions of the frame) and shape.
"""
from __future__ import annotations

from pathlib import Path

VERTICAL_BELOW = 0.9      # picture width/height under this = vertical (9:16 is 0.56, 3:4 is 0.75)
MIN_BAR = 0.04            # ignore "bars" thinner than 4% of the frame (noise, borders)
DARK = 22                 # pixel brightness that counts as black-bar black (0-255)
FILLED = 0.02             # a row/column is black bar only if almost none of it is lit, in every frame
                          # (dark-mode websites and dark game scenes have text/detail, so they stay picture)
SYMMETRY = 0.03           # bars must match left/right (and top/bottom) within 3% of the frame, like real
                          # letterboxing; one-sided dark areas are part of the stream layout, never trimmed


def _span(filled) -> tuple[int, int] | None:
    import numpy as np
    idx = np.flatnonzero(filled)
    if idx.size == 0:
        return None
    return int(idx[0]), int(idx[-1]) + 1


def content_box(images: list[Path]) -> dict | None:
    """Box {x, y, w, h} (fractions) of the real picture across the frames, plus `aspect` (real pixel
    width/height) and `orientation` ('vertical' | 'horizontal'). None if no frame could be read."""
    import cv2
    import numpy as np
    union = None
    W = H = 0
    for p in images:
        img = cv2.imread(str(p))
        if img is None:
            continue
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        lit = gray > DARK
        union = lit if union is None or union.shape != lit.shape else (union | lit)
        H, W = gray.shape
    if union is None:
        return None
    # columns first, then rows measured only inside those columns (and columns again inside those rows),
    # so side bars don't make picture rows look "mostly black" and vice versa
    cols = _span(union.mean(axis=0) > FILLED)
    rows = _span(union[:, cols[0]:cols[1]].mean(axis=1) > FILLED) if cols else None
    if rows:
        cols = _span(union[rows[0]:rows[1], :].mean(axis=0) > FILLED) or cols
    if not cols or not rows:                       # all dark (fade to black): assume the full frame
        cols, rows = (0, W), (0, H)
    x0, x1 = cols
    y0, y1 = rows
    # thin bars are just noise: snap them back to the frame edge
    if x0 < W * MIN_BAR: x0 = 0
    if W - x1 < W * MIN_BAR: x1 = W
    if y0 < H * MIN_BAR: y0 = 0
    if H - y1 < H * MIN_BAR: y1 = H
    if abs(x0 - (W - x1)) > W * SYMMETRY:        # lopsided "bars" = dark part of the layout: keep everything
        x0, x1 = 0, W
    if abs(y0 - (H - y1)) > H * SYMMETRY:
        y0, y1 = 0, H
    aspect = (x1 - x0) / max(1, (y1 - y0))
    return {"x": round(x0 / W, 4), "y": round(y0 / H, 4), "w": round((x1 - x0) / W, 4), "h": round((y1 - y0) / H, 4),
            "aspect": round(aspect, 3), "orientation": "vertical" if aspect < VERTICAL_BELOW else "horizontal"}


def is_full_frame(box: dict | None) -> bool:
    return not box or (box["x"] == 0 and box["y"] == 0 and box["w"] == 1 and box["h"] == 1)
