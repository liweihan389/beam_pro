from dataclasses import replace
import time

import numpy as np
import pytest

from beamic_pro.pixel_scale import frame_pixel_scale
from beamic_pro.preview import PreviewFrame
from conftest import image_frame


def preview(source="SP932U #test", binning=2):
    return PreviewFrame(1, np.zeros((8, 8)), time.monotonic_ns(), "preview",
                        metadata={"source": source, "binning": binning})


def test_full_and_binned_radii_convert_to_the_same_physical_size():
    full = frame_pixel_scale(preview(binning=1))
    binned = frame_pixel_scale(preview(binning=2))
    assert full.pitch_um == pytest.approx(3.45)
    assert binned.pitch_um == pytest.approx(6.9)
    assert 100 * full.pitch_um == pytest.approx(50 * binned.pitch_um)


def test_frame_pitch_is_already_effective_and_does_not_get_binned_twice():
    frame = replace(image_frame(), pixel_pitch_um=6.9,
                    metadata={"source": "SP932U #test", "binning": 2})
    assert frame_pixel_scale(frame).pitch_um == pytest.approx(6.9)
    assert frame_pixel_scale(frame).basis == "frame_pixel_pitch"


def test_preview_preset_does_not_promote_unknown_calibration_or_modify_pixels():
    frame = preview()
    original = dict(frame.metadata)
    scale = frame_pixel_scale(frame)
    assert scale.model == "SP932U" and scale.basis == "camera_preset"
    assert frame.pixel_pitch_um is None and frame.full_scale is None
    assert not frame.exposure_verified and not frame.saturation_verified
    assert frame.metadata == original and not frame.pixels.flags.writeable
    assert frame_pixel_scale(preview(source="unrelated camera")).pitch_um is None
    assert frame_pixel_scale(preview(source="unrelated camera"), preset="SP932U").pitch_um == pytest.approx(6.9)


@pytest.mark.parametrize("binning", [None, 0, 1.5, 4, True, float("nan")])
def test_unknown_binning_cannot_silently_assume_native_pitch(binning):
    scale = frame_pixel_scale(preview(binning=binning))
    assert scale.pitch_um is None
    assert "分箱倍率" in scale.reason
