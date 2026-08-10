import io

import numpy as np
from PIL import Image

from gradekit import frameio


def test_luma99_orders_by_brightness():
    """The brightest-frame picker ranks frames by _luma99; a brighter frame must score higher
    so extract_brightest_frame selects the worst-case (most-likely-to-clip) frame."""
    dim = np.full((16, 16, 3), 0.30)
    bright = np.full((16, 16, 3), 0.95)
    assert frameio._luma99(bright) > frameio._luma99(dim)


def test_luma99_ignores_tiny_speckle():
    """99.5th percentile ignores a handful of stray hot pixels, so a single specular glint
    doesn't make an otherwise-normal frame masquerade as the brightest."""
    frame = np.full((100, 100, 3), 0.40)
    frame[0, 0] = 1.0  # one blown pixel (0.01% of the frame)
    assert frameio._luma99(frame) < 0.5


def test_image_file_api_writes_png_without_closing_handle():
    handle = io.BytesIO()
    frame = np.full((4, 6, 3), 0.25)

    frameio.save_image_rgb_file(handle, frame, image_format="PNG")

    assert not handle.closed
    handle.seek(0)
    with Image.open(handle) as image:
        assert image.format == "PNG"
        assert image.mode == "RGB"
        assert image.size == (6, 4)


def test_side_by_side_file_api_adds_separator_without_closing_handle():
    handle = io.BytesIO()
    before = np.zeros((3, 5, 3))
    after = np.ones((3, 5, 3))

    frameio.save_side_by_side_file(handle, before, after)

    assert not handle.closed
    handle.seek(0)
    with Image.open(handle) as image:
        assert image.format == "PNG"
        assert image.size == (18, 3)
