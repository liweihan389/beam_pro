from dataclasses import replace
import time

import numpy as np
import pytest

from beamic_pro.app import Window
from beamic_pro.display import DisplaySettings
from beamic_pro.preview import PreviewFrame
from beamic_pro.view import BeamView
from conftest import image_frame


def preview(pixels, identity=1, scale=4095, key="binning"):
    return PreviewFrame(identity, np.array(pixels, dtype=np.float64, copy=True),
                        time.monotonic_ns(), key, metadata={"preview_nominal_ceiling": scale})


def rgb(view, x, y):
    return view.image_item.pixmap().toImage().pixelColor(x, y).getRgb()[:3]


def test_low_signal_does_not_become_white_and_fit_cannot_rescale_it(application, good_fit):
    pixels = np.random.default_rng(13).uniform(1, 12, (32, 64))
    pixels[10, 20] = 100
    view = BeamView()
    try:
        first = preview(pixels)
        view.set_image(first, replace(good_fit, amplitude=100, boundary_fraction=.03))
        color = rgb(view, 20, 10)
        assert max(color) < 100  # Weak signals stay near the dark end of the actual palette.
        brighter_scene = pixels.copy()
        brighter_scene[12, 30] = 4095
        view.set_image(preview(brighter_scene, 2), replace(good_fit, frame_id=2, amplitude=4095, boundary_fraction=.8))
        assert rgb(view, 20, 10) == color  # Same counts, same color despite a different frame peak and fit.
        assert rgb(view, 30, 12) == (255, 255, 255)
        view.set_image(preview(pixels / 2, 3))
        assert sum(rgb(view, 20, 10)) < sum(color)
        np.testing.assert_array_equal(first.pixels, pixels)
        assert not first.pixels.flags.writeable
        assert first.full_scale is None and not first.saturation_verified
    finally:
        view.close()


def test_saturation_is_white_negative_counts_are_dark_and_numeric_data_are_preserved(application):
    pixels = np.zeros((8, 8))
    pixels[0, :5] = [-20, 0, 4094, 4095, 5000]
    frame = preview(pixels)
    view = BeamView()
    try:
        view.set_image(frame)
        assert rgb(view, 0, 0) == rgb(view, 1, 0)
        assert rgb(view, 2, 0) != (255, 255, 255)
        assert rgb(view, 3, 0) == rgb(view, 4, 0) == (255, 255, 255)
        np.testing.assert_array_equal(frame.pixels, pixels)
        assert frame.full_scale is None and not frame.exposure_verified
    finally:
        view.close()


@pytest.mark.parametrize("missing_scale", [None, 0, float("nan"), float("inf"), "invalid", True])
def test_unknown_new_format_does_not_inherit_old_white_point_or_auto_stretch(application, missing_scale):
    pixels = np.zeros((8, 8))
    pixels[2, 3] = 100
    view = BeamView()
    try:
        view.set_image(preview(pixels))
        frame = preview(pixels, 2, missing_scale, "full-frame")
        view.set_image(frame)
        assert rgb(view, 3, 2) == rgb(view, 0, 0)
        assert "缺少白点参考" in view.display_levels.note
        view.set_display_mode("auto")  # Explicit choice immediately recolors the same cached frame.
        assert view.rendered_frame is frame
        assert rgb(view, 3, 2) == (255, 255, 255)
        assert "自动拉伸" in view.display_levels.note
        view.set_display_mode("fixed")
        assert rgb(view, 3, 2) == rgb(view, 0, 0)
    finally:
        view.close()


def test_device_full_scale_precedes_preview_reference(application):
    frame = replace(image_frame(shape=(8, 8)), metadata={"preview_nominal_ceiling": 255})
    view = BeamView()
    try:
        view.set_image(frame)
        assert view.display_levels.white == 4095
        assert "设备量程" in view.display_levels.note
    finally:
        view.close()


def test_mode_switch_preserves_measurement_and_reference_and_survives_restart(application, tmp_path, good_fit):
    window = Window(tmp_path)
    frame = preview(np.pad(np.array([[100.]]), 5))
    try:
        assert window.display_mode_input.currentData() == window.view.display_mode == "fixed"
        window.last_frame = frame
        window.view.set_image(frame)
        window.view.overlays(good_fit)
        window.view.toggle_fixed_circle()
        window.view.selection = (1, 2, 5, 6)
        capture = window.capture = object()
        epoch = window.exposure.state.epoch
        auto_exposure = window.exposure.enabled
        window.display_mode_input.setCurrentIndex(1)
        assert rgb(window.view, 5, 5) == (255, 255, 255)
        assert "自动拉伸" in window.display_note.text()
        assert window.capture is capture and window.last_frame is frame
        assert window.view.fixed_fit is good_fit and window.view.current_fit is good_fit
        assert window.view.selection == (1, 2, 5, 6)
        assert window.exposure.enabled == auto_exposure and window.exposure.state.epoch == epoch
        assert not window.pending_exposure
    finally:
        window.close()
    reopened = Window(tmp_path)
    try:
        assert reopened.display_mode_input.currentData() == reopened.view.display_mode == "auto"
        reopened.display_mode_input.setCurrentIndex(0)
        assert DisplaySettings.load(tmp_path / "display-settings.json").mode == "fixed"
    finally:
        reopened.close()
    (tmp_path / "display-settings.json").write_text('{"mode":"unsupported"}', encoding="utf-8")
    assert DisplaySettings.load(tmp_path / "display-settings.json").mode == "fixed"
