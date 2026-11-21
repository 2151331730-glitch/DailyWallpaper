# tests/test_prefilter.py
import numpy as np
from PIL import Image

from dailywallpaper.analysis.images import dhash
from dailywallpaper.analysis.prefilter import prefilter
from dailywallpaper.config import SourcesSection
from dailywallpaper.sources.base import Candidate


def _candidate(width=3840, height=2160, media_type="image"):
    return Candidate("wallhaven", "x", "", "", "", "", media_type, width, height, 0, [], {})


def _checkerboard(width=512, height=320, cell=8):
    arr = (((np.indices((height, width)).sum(axis=0) // cell) % 2) * 255).astype(np.uint8)
    return Image.fromarray(np.stack([arr] * 3, axis=-1))


def test_sharp_image_passes_blur(tmp_path):
    path = tmp_path / "sharp.png"
    _checkerboard().save(path)

    result = prefilter(path, _candidate(), SourcesSection(), [])

    assert "blur" not in result.reasons


def test_uniform_image_fails_blur(tmp_path):
    path = tmp_path / "gray.png"
    Image.new("RGB", (512, 320), (128, 128, 128)).save(path)

    result = prefilter(path, _candidate(), SourcesSection(), [])

    assert "blur" in result.reasons


def test_black_bars_rejected(tmp_path):
    arr = np.full((320, 512, 3), 200, dtype=np.uint8)
    arr[:20, :] = 0
    arr[-20:, :] = 0
    path = tmp_path / "bars.png"
    Image.fromarray(arr).save(path)

    result = prefilter(path, _candidate(), SourcesSection(), [])

    assert "black_bars" in result.reasons


def test_pillar_bars_rejected(tmp_path):
    arr = np.full((320, 512, 3), 200, dtype=np.uint8)
    arr[:, :40] = 3  # JPEG-ish near-black, not exactly 0
    arr[:, -36:] = 3
    path = tmp_path / "pillars.png"
    Image.fromarray(arr).save(path)

    assert "black_bars" in prefilter(path, _candidate(), SourcesSection(), []).reasons


def test_a_workshop_cover_s_padding_is_not_the_wallpaper_s(tmp_path):
    # Steam pads every cover to its square card; the scene itself is 16:9.
    arr = np.full((512, 512, 3), 200, dtype=np.uint8)
    arr[:112, :] = 0
    arr[-112:, :] = 0
    path = tmp_path / "cover.png"
    Image.fromarray(arr).save(path)

    for media in ("scene", "video"):
        reasons = prefilter(path, _candidate(0, 0, media_type=media), SourcesSection(), []).reasons
        assert "black_bars" not in reasons, media


def _dark_art(tmp_path, name, paint):
    arr = np.zeros((320, 512, 3), dtype=np.uint8)
    paint(arr)
    path = tmp_path / name
    Image.fromarray(arr).save(path)
    return path


def test_dark_pictures_are_not_mistaken_for_bars(tmp_path):
    """105 of 143 "black_bars" rejections on 2026-11-21 had no bars at all:
    a portrait on a black backdrop, a black hole, clouds under a night sky.
    Dark and moody is what this library's ratings like best."""

    def portrait(arr):  # black above and beside the subject, body to the bottom edge
        arr[100:, 150:360] = 180

    def subject_on_black(arr):  # centred, black on all four sides
        arr[90:230, 180:330] = 220

    def night_sky(arr):  # black top half, clouds to every other edge
        arr[160:, :] = 230
        arr[::7, ::11] = 255  # a few stars

    def one_dark_side(arr):  # black on the left only
        arr[:, 150:] = 120

    for name, paint in (
        ("portrait.png", portrait),
        ("subject.png", subject_on_black),
        ("sky.png", night_sky),
        ("side.png", one_dark_side),
    ):
        path = _dark_art(tmp_path, name, paint)
        reasons = prefilter(path, _candidate(), SourcesSection(), []).reasons
        assert "black_bars" not in reasons, name


def test_duplicate_rejected_by_hash(tmp_path):
    path = tmp_path / "dup.png"
    _checkerboard().save(path)

    result = prefilter(path, _candidate(), SourcesSection(), [dhash(path)])

    assert "duplicate" in result.reasons


def test_low_resolution_rejected(tmp_path):
    path = tmp_path / "small.png"
    _checkerboard(400, 300).save(path)

    result = prefilter(path, _candidate(1280, 720), SourcesSection(), [])

    assert "resolution" in result.reasons


def test_wrong_aspect_rejected(tmp_path):
    path = tmp_path / "tall.png"
    _checkerboard(300, 500).save(path)

    result = prefilter(path, _candidate(3000, 5000), SourcesSection(), [])

    assert "aspect" in result.reasons


def test_scene_without_dimensions_is_not_rejected_for_aspect(tmp_path):
    path = tmp_path / "scene.png"
    _checkerboard().save(path)

    result = prefilter(path, _candidate(0, 0, media_type="scene"), SourcesSection(), [])

    assert "aspect" not in result.reasons
    assert "resolution" not in result.reasons
