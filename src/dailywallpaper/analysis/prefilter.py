# src/dailywallpaper/analysis/prefilter.py
"""Cheap, non-model checks that reject hopeless candidates before analysis."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from .images import dhash, hamming

BLUR_VARIANCE = 100.0
# Letterbox / pillarbox bars: padding someone baked into the file. A bar is a
# run of edge rows (or columns) that are black all the way across, they come
# in a balanced pair on opposite sides, and the picture between them reaches
# the other two edges.
BAR_LEVEL = 16  # JPEG noise lifts a pure black bar to a few levels
BAR_FILL = 0.98  # of a row that must be black for the row to be a bar
BAR_MIN = 0.02  # of the image a bar must cover to count
BAR_BALANCE = 0.6  # the thinner bar is at least this share of the thicker
BAR_NONE = 0.005  # the other two edges carry picture: at most this much black
DUPLICATE_DISTANCE = 8
MIN_DECODED_SIDE = 32


def _run(black_lines) -> int:
    """How many leading entries are True."""
    return len(black_lines) if black_lines.all() else int(np.argmin(black_lines))


def letterboxed(gray) -> bool:
    """Black bands the picture was padded with -- not a dark picture.

    The old test called any 5% edge strip with 15% of its pixels under 10 a
    bar, so a portrait on a black studio backdrop, a night sky or a space scene
    was dropped before the model saw it: 105 of 143 such rejections on this
    machine had no bars at all (2026-11-21), and dark, moody pictures are what
    this library's ratings like best.
    """
    black = gray < BAR_LEVEL
    rows = black.mean(axis=1) >= BAR_FILL
    cols = black.mean(axis=0) >= BAR_FILL
    height, width = gray.shape
    top, bottom = _run(rows) / height, _run(rows[::-1]) / height
    left, right = _run(cols) / width, _run(cols[::-1]) / width

    def pair(one, other, side_a, side_b) -> bool:
        thin, thick = min(one, other), max(one, other)
        return (
            thin >= BAR_MIN
            and thin >= BAR_BALANCE * thick
            and max(side_a, side_b) <= BAR_NONE
        )

    return pair(top, bottom, left, right) or pair(left, right, top, bottom)


@dataclass(frozen=True)
class PrefilterResult:
    ok: bool
    reasons: list[str]
    dhash: str


def prefilter(path: Path, candidate, cfg, recent_hashes) -> PrefilterResult:
    """Return every reason a candidate fails; ``ok`` is true when there are none."""
    reasons: list[str] = []

    if candidate.media_type == "image":
        if candidate.width < cfg.min_width or candidate.height < cfg.min_height:
            reasons.append("resolution")
        ratio = candidate.width / candidate.height if candidate.height else 0
        if not (cfg.aspect_min <= ratio <= cfg.aspect_max):
            reasons.append("aspect")
    # scene/video carry no preview dimensions; spec 8.2 says not to hard-filter
    # them by aspect (a scene is rendered live and a video is measured later).

    with Image.open(path) as im:
        if im.width < MIN_DECODED_SIDE or im.height < MIN_DECODED_SIDE:
            reasons.append("decode")
        gray = np.asarray(im.convert("L"), dtype=np.float32)
        gy, gx = np.gradient(gray)
        if float((gx * gx + gy * gy).var()) < BLUR_VARIANCE:
            reasons.append("blur")
        # Only a picture's preview shows its own bars. A workshop cover is
        # padded to Steam's square card whatever the wallpaper is (the 16:9
        # Rhine Lab scene sat between two bands), and a video is judged from
        # a tiled contact sheet -- same reason the aspect test skips them.
        if candidate.media_type == "image" and letterboxed(gray):
            reasons.append("black_bars")

    digest = dhash(path)
    if any(hamming(digest, other) < DUPLICATE_DISTANCE for other in recent_hashes):
        reasons.append("duplicate")

    return PrefilterResult(not reasons, reasons, digest)
