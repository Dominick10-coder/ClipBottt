"""Vertical 1080x1920 layouts as ffmpeg filter graphs. Pure functions (easy to test).

Facecam boxes are stored as fractions of the source frame {x, y, w, h} (0..1), so they work for any
source resolution; ffmpeg's crop filter evaluates them against iw/ih.

Layouts
  centered : the whole stream, centered, with a blurred copy of the clip above and below. The default
             for everything except sports reactions. Black bars around the picture are trimmed first.
  vertical : picked automatically when the stream's picture is phone-shaped (taller than wide): the
             picture fills the 9:16 screen instead of being shrunk into a strip in the middle.
  stacked  : facecam on top (1080x760), gameplay center crop below (1080x1160). For GAMING streams.
  facecam  : facecam only, over a blurred copy of itself. Used for sports watch parties / Just Chatting
             so a TV/league broadcast on screen never ends up in the clip.
"""
from __future__ import annotations

OUT_W, OUT_H = 1080, 1920
TOP_H = 760                       # stacked: facecam height
BOTTOM_H = OUT_H - TOP_H          # stacked: gameplay height
FACE_SQ, FACE_Y = 1080, 260       # facecam layout: square face crop placed here (captions go below it)
LAYOUTS = ("centered", "vertical", "stacked", "facecam")
VERTICAL_CAPTION_Y = 1450        # vertical: captions in the lower third, over the picture
# Categories where the "gameplay" area is a real game, so stacked is allowed
NON_GAME_CATEGORIES = {"just chatting", "special events", "sports", "irl", "talk shows & podcasts", "music"}


class LayoutError(ValueError):
    pass


def validate_box(box: dict | None) -> dict:
    if not box:
        raise LayoutError("No facecam box saved for this streamer yet")
    b = {k: float(box[k]) for k in ("x", "y", "w", "h")}
    if not (0 <= b["x"] < 1 and 0 <= b["y"] < 1 and 0.03 <= b["w"] <= 1 and 0.03 <= b["h"] <= 1):
        raise LayoutError("Facecam box is out of range")
    b["w"] = min(b["w"], 1 - b["x"])
    b["h"] = min(b["h"], 1 - b["y"])
    return b


def broadcast_risk(category: str, sports_reaction: bool) -> bool:
    """Sports reactions and Twitch's Sports category usually have the TV/league broadcast on screen."""
    return bool(sports_reaction) or (category or "").strip().lower() == "sports"


def default_layout(category: str, sports_reaction: bool, preferred: str = "centered") -> str:
    """Sports reactions -> face only (never the broadcast). Everything else -> your preferred layout
    (default: the whole stream centered), except stacked, which only makes sense for real games."""
    if broadcast_risk(category, sports_reaction):
        return "facecam"
    if preferred == "stacked" and (category or "").strip().lower() in NON_GAME_CATEGORIES:
        return "centered"
    return preferred if preferred in LAYOUTS else "centered"


def check_layout_allowed(layout: str, category: str, sports_reaction: bool) -> None:
    if layout not in LAYOUTS:
        raise LayoutError(f"Unknown layout {layout!r}")
    if layout in ("centered", "vertical", "stacked") and broadcast_risk(category, sports_reaction):
        raise LayoutError("Sports reactions use the face-only layout, so the TV/league broadcast on screen "
                          "never ends up in your clip.")
    if layout == "stacked" and (category or "").strip().lower() in NON_GAME_CATEGORIES:
        raise LayoutError("Stacked needs real gameplay below the camera; this stream is a screen share or "
                          "chatting. Use centered or facecam.")


def _crop(box: dict) -> str:
    # even-sized crop so x264 is happy
    return (f"crop=w='trunc(iw*{box['w']:.5f}/2)*2':h='trunc(ih*{box['h']:.5f}/2)*2'"
            f":x='iw*{box['x']:.5f}':y='ih*{box['y']:.5f}'")


def _content_crop(content: dict | None) -> str:
    """Trim black bars: crop to the real picture (fractions of the frame), or nothing if it's the full frame."""
    if not content or (content["x"] == 0 and content["y"] == 0 and content["w"] == 1 and content["h"] == 1):
        return ""
    return _crop(validate_box(content)) + ","


def video_height(layout: str, zoom: float = 1.0, aspect: float = 16 / 9) -> int:
    """Height in px of the sharp picture on the 1080x1920 screen (what ffmpeg produces)."""
    aspect = max(0.3, float(aspect or 16 / 9))
    if layout == "vertical":
        return min(OUT_H, round(OUT_W / aspect / 2) * 2)
    return min(OUT_H, round(OUT_W / aspect * max(1.0, zoom) / 2) * 2)


def filter_graph(layout: str, box: dict | None, ass_file: str = "subs.ass", fps: int = 60, zoom: float = 1.0,
                 content: dict | None = None) -> str:
    """Returns a -filter_complex graph reading [0:v] and producing [v]. `content` = where the real picture
    is inside the frame (from clipper.shape), used by centered/vertical to drop black bars."""
    tail = f"fps={fps},ass={ass_file},format=yuv420p[v]"
    pre = _content_crop(content)
    if layout == "vertical":
        return (
            f"[0:v]{pre}split=2[a][b];"
            f"[a]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos,crop={OUT_W}:{OUT_H},"
            f"gblur=sigma=32,eq=brightness=-0.16:saturation=1.15,setsar=1[bg];"
            f"[b]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1[fg];"
            f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2,{tail}"
        )
    if layout == "centered":
        z = max(1.0, min(1.6, float(zoom)))
        fg = f"scale={OUT_W}:-2:flags=lanczos" if z == 1.0 else f"scale={int(OUT_W * z) // 2 * 2}:-2:flags=lanczos,crop={OUT_W}:ih"
        fg += f",crop=iw:'min(ih,{OUT_H})'"          # a squarer picture can't overflow the screen
        return (
            f"[0:v]{pre}split=2[a][b];"
            f"[a]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos,crop={OUT_W}:{OUT_H},"
            f"gblur=sigma=32,eq=brightness=-0.16:saturation=1.15,setsar=1[bg];"
            f"[b]{fg},setsar=1[fg];"
            f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2,{tail}"
        )
    b = validate_box(box)
    if layout == "stacked":
        return (
            f"[0:v]split=2[a][b];"
            f"[a]{_crop(b)},scale={OUT_W}:{TOP_H}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={OUT_W}:{TOP_H},setsar=1[face];"
            f"[b]crop=w='trunc(ih*{OUT_W}/{BOTTOM_H}/2)*2':h=ih:x='(iw-ow)/2':y=0,"
            f"scale={OUT_W}:{BOTTOM_H}:flags=lanczos,setsar=1[game];"
            f"[face][game]vstack=inputs=2,{tail}"
        )
    if layout == "facecam":
        return (
            f"[0:v]{_crop(b)},split=2[f1][f2];"
            f"[f1]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos,crop={OUT_W}:{OUT_H},"
            f"gblur=sigma=28,eq=brightness=-0.12:saturation=1.1,setsar=1[bg];"
            f"[f2]scale={OUT_W}:{FACE_SQ}:force_original_aspect_ratio=increase:flags=lanczos,crop={OUT_W}:{FACE_SQ},setsar=1[fg];"
            f"[bg][fg]overlay=x=0:y={FACE_Y},{tail}"
        )
    raise LayoutError(f"Unknown layout {layout!r}")


def caption_y(layout: str, zoom: float = 1.0, aspect: float = 16 / 9) -> int:
    """Vertical center for captions: on the seam for stacked, in the band below the video for centered,
    lower third for facecam and vertical."""
    if layout == "stacked":
        return TOP_H
    if layout == "vertical":
        return VERTICAL_CAPTION_Y
    if layout == "centered":
        video_h = video_height(layout, zoom, aspect)
        band = (OUT_H - video_h) // 2
        return (OUT_H + video_h) // 2 + 150 if band >= 260 else VERTICAL_CAPTION_Y
    return FACE_Y + FACE_SQ + 150


def hook_y(layout: str, zoom: float = 1.0, aspect: float = 16 / 9) -> int | None:
    """Centered layout: hook sits in the band just above the video. Others: top of the screen (None)."""
    if layout == "centered":
        video_h = video_height(layout, zoom, aspect)
        band = (OUT_H - video_h) // 2
        return band - 140 if band >= 260 else None
    return None
