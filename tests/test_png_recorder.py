from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from simple_astro_cap.recording.png_recorder import PngRecorder

from .conftest import make_frame


@pytest.mark.parametrize("bits", [8, 16])
def test_recorded_png_holds_the_exact_pixels(tmp_path, bits):
    frame = make_frame(3, w=16, h=8, bits=bits)
    rec = PngRecorder()
    rec.start(tmp_path)
    rec.on_frame(frame)
    rec.stop()
    assert rec.error is None
    (png,) = tmp_path.glob("*.png")
    saved = np.array(Image.open(png))
    assert saved.dtype == frame.data.dtype
    assert np.array_equal(saved, frame.data)
