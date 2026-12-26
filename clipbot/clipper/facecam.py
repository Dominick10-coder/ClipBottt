"""Automatic facecam finder (so auto-clips don't need you to draw a box).

Grabs a few frames from the VOD, runs OpenCV's YuNet face detector on each, keeps the face that
appears in the same place in most frames (a streamer's camera doesn't move; faces in gameplay do),
then grows that face into a camera-shaped box. The box is saved per streamer with auto=True; you can
redraw it in the clip studio any time.
"""
from __future__ import annotations

import logging
from pathlib import Path

from clipbot.config import ROOT

log = logging.getLogger(__name__)
MODEL = ROOT / "models" / "yunet" / "face_detection_yunet_2023mar.onnx"


def faces_in(image_path: Path, min_score: float = 0.8) -> list[dict]:
    """Faces as fractions of the frame: {cx, cy, w, h, score}."""
    import cv2
    img = cv2.imread(str(image_path))
    if img is None:
        return []
    h, w = img.shape[:2]
    scale = 960 / w if w > 960 else 1.0
    if scale != 1.0:
        img = cv2.resize(img, (int(w * scale), int(h * scale)))
    ih, iw = img.shape[:2]
    det = cv2.FaceDetectorYN.create(str(MODEL), "", (iw, ih), score_threshold=min_score)
    _, found = det.detect(img)
    out = []
    for f in found if found is not None else []:
        x, y, fw, fh, score = float(f[0]), float(f[1]), float(f[2]), float(f[3]), float(f[-1])
        if fw < 12 or fh < 12:
            continue
        out.append({"cx": (x + fw / 2) / iw, "cy": (y + fh / 2) / ih, "w": fw / iw, "h": fh / ih, "score": score})
    return out


def pick_camera_face(frames: list[list[dict]], tol: float = 0.06, prefer: dict | None = None) -> dict | None:
    """The face seen at (nearly) the same spot in the most frames; ties go to a face inside `prefer` (where
    the streamer's cam usually is), then to the bigger face. Without the `prefer` tie-break a player's face in
    a broadcast close-up can beat a small cam."""
    def closeness(f):                      # higher = nearer the middle of where the cam usually is
        if not prefer:
            return 0.0
        px, py = prefer["x"] + prefer["w"] / 2, prefer["y"] + prefer["h"] / 2
        return -((f["cx"] - px) ** 2 + (f["cy"] - py) ** 2) ** 0.5
    best, best_key = None, (0, -9.0, 0.0)
    all_faces = [f for fr in frames for f in fr]
    for f in all_faces:
        hits = sum(1 for fr in frames if any(abs(g["cx"] - f["cx"]) < tol and abs(g["cy"] - f["cy"]) < tol for g in fr))
        key = (hits, closeness(f), f["w"] * f["h"])
        if key > best_key:
            best, best_key = {**f, "hits": hits}, key
    if not best:
        return None
    if best["hits"] < 2 and not (len(frames) == 1 or best["score"] > 0.92):
        return None                        # only seen once: probably a face in the gameplay, not the cam
    return best


def face_to_box(face: dict) -> dict:
    """Grow a face into a webcam-shaped box (16:9-ish on a 16:9 frame, face in the upper middle)."""
    fh = face["h"]
    if fh > 0.28:                          # camera fills the screen (IRL / Just Chatting full-cam)
        side = min(1.0, fh * 2.6)
    else:                                  # small overlay cam: the face is roughly a third of its height
        side = min(0.6, fh / 0.32)
    w = h = side                           # equal fractions = same shape as the frame (16:9)
    x = face["cx"] - w / 2
    y = face["cy"] - h * 0.42
    x, y = min(max(0.0, x), 1 - w), min(max(0.0, y), 1 - h)
    snap = 0.07                            # overlays usually sit against an edge
    if x < snap: x = 0.0
    if y < snap: y = 0.0
    if 1 - (x + w) < snap: x = 1 - w
    if 1 - (y + h) < snap: y = 1 - h
    return {"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)}


def face_square(face: dict, frame_aspect: float = 16 / 9, face_share: float = 0.45) -> dict:
    """Box for the face-only layout: square in pixels (the layout shows a 1080x1080 square, so nothing in the
    box gets cut) and centered on the face, which fills about `face_share` of its height. Anything outside the
    box is never shown, which keeps a sports broadcast out of the clip."""
    h = min(1.0, face["h"] / face_share)
    w = min(1.0, h / frame_aspect)
    x = min(max(0.0, face["cx"] - w / 2), 1 - w)
    y = min(max(0.0, face["cy"] - h * 0.45), 1 - h)
    return {"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)}


def detect_facecam(video_id: str, times: list[float], ffmpeg: str) -> dict | None:
    from clipbot.clipper.render import grab_frame
    if not MODEL.exists():
        log.warning("Face model missing at %s", MODEL)
        return None
    frames = []
    for t in times:
        try:
            p = grab_frame(video_id, t, ROOT / "cache" / "frames" / f"{video_id}_{int(t)}.jpg", ffmpeg)
            frames.append(faces_in(p))
        except Exception as e:
            log.info("Frame grab at %.0fs failed: %s", t, e)
    face = pick_camera_face([f for f in frames if f] or [[]])
    if not face:
        return None
    box = face_to_box(face)
    log.info("Facecam found automatically (seen in %d/%d frames): %s", face["hits"], len(frames), box)
    return {**box, "auto": True, "confidence": round(face["score"], 2)}
