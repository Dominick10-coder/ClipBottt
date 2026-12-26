"""Horizontal / vertical picture detection and the vertical layout."""
import cv2
import numpy as np

from clipbot.clipper.layout import caption_y, check_layout_allowed, filter_graph, hook_y, video_height, LayoutError
from clipbot.clipper.shape import content_box, is_full_frame
import pytest


def _frame(tmp_path, name, w=1920, h=1080, pic=None, chat_on_bar=False):
    """A noisy 'stream picture' inside a black frame. pic = (x0, y0, x1, y1) in px, default full frame."""
    rng = np.random.default_rng(len(name))
    img = np.zeros((h, w, 3), np.uint8)
    x0, y0, x1, y1 = pic or (0, 0, w, h)
    img[y0:y1, x0:x1] = rng.integers(60, 255, (y1 - y0, x1 - x0, 3), dtype=np.uint8)
    if chat_on_bar:                                  # chat text drawn on the left black bar
        for i in range(12):
            cv2.putText(img, "chatter: LMAO", (10, 60 + i * 70), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    p = tmp_path / f"{name}.jpg"
    cv2.imwrite(str(p), img)
    return p


def test_widescreen_is_horizontal_full_frame(tmp_path):
    c = content_box([_frame(tmp_path, "a"), _frame(tmp_path, "b")])
    assert c["orientation"] == "horizontal" and is_full_frame(c)
    assert abs(c["aspect"] - 16 / 9) < 0.01


def test_phone_feed_with_black_bars_is_vertical(tmp_path):
    # 9:16 picture (608x1080) centered in a 1920x1080 frame, chat on the bar
    pic = (656, 0, 1264, 1080)
    c = content_box([_frame(tmp_path, f"v{i}", pic=pic) for i in range(3)])
    assert c["orientation"] == "vertical"
    assert abs(c["x"] - 656 / 1920) < 0.01 and abs(c["w"] - 608 / 1920) < 0.01 and c["h"] == 1
    assert 0.5 < c["aspect"] < 0.62


def test_anything_drawn_on_the_bars_keeps_the_whole_frame(tmp_path):
    # chat on a bar (or a facecam sitting there) means it isn't empty: never trim it away
    c = content_box([_frame(tmp_path, "cb", pic=(656, 0, 1264, 1080), chat_on_bar=True)])
    assert is_full_frame(c) and c["orientation"] == "horizontal"
    # one-sided dark area (dark-mode website on the left) is part of the layout, not a bar
    c = content_box([_frame(tmp_path, "ls", pic=(600, 0, 1920, 1080))])
    assert is_full_frame(c)


def test_4_3_feed_is_horizontal_with_bars_trimmed(tmp_path):
    c = content_box([_frame(tmp_path, "q", pic=(240, 0, 1680, 1080))])
    assert c["orientation"] == "horizontal" and not is_full_frame(c)
    assert abs(c["aspect"] - 4 / 3) < 0.01


def test_true_vertical_source(tmp_path):
    c = content_box([_frame(tmp_path, "t", w=1080, h=1920)])
    assert c["orientation"] == "vertical" and is_full_frame(c)


def test_all_black_frame_falls_back_to_full(tmp_path):
    c = content_box([_frame(tmp_path, "k", pic=(0, 0, 1, 1))])
    assert is_full_frame(c)


def test_vertical_layout_graph_and_captions():
    content = {"x": 0.3417, "y": 0.0, "w": 0.3167, "h": 1.0}
    g = filter_graph("vertical", None, content=content)
    assert g.startswith("[0:v]crop=") and "force_original_aspect_ratio=decrease" in g and g.endswith("[v]")
    assert video_height("vertical", aspect=9 / 16) == 1920
    assert caption_y("vertical") == 1450 and hook_y("vertical") is None
    # centered with a full frame has no crop; with a 4:3 picture the bars are trimmed and captions move up
    assert "crop=w=" not in filter_graph("centered", None)
    assert "crop=w=" in filter_graph("centered", None, content={"x": 0.125, "y": 0, "w": 0.75, "h": 1})
    assert caption_y("centered", aspect=4 / 3) == (1920 + 810) // 2 + 150


def test_vertical_follows_broadcast_rule():
    with pytest.raises(LayoutError):
        check_layout_allowed("vertical", "Just Chatting", sports_reaction=True)
    check_layout_allowed("vertical", "IRL", sports_reaction=False)


def test_vod_audio_refuses_bad_windows(tmp_path):
    """A wrong VOD offset once asked for hours of audio and stalled ClipBot for days."""
    import pytest
    from clipbot.moments.media import MediaError, download_vod_audio
    for start, end in [(0, -72351), (100, 100), (0, 72000)]:
        with pytest.raises(MediaError):
            download_vod_audio("1", start, end, tmp_path, "ffmpeg")
