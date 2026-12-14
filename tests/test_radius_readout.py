from dataclasses import replace
import json
import time

import numpy as np
import pytest
from scipy.special import eval_genlaguerre

from beamic_sdk import BeamFit
from beamic_pro.app import Window
from beamic_pro.preview import PreviewFrame
from beamic_pro.radius_readout import RadiusSettings, radius_readout


def frame_and_fit(p=0, order=0, binning=1):
    # Independently integrate the analytical LG intensity, rather than making a
    # fake fit whose dimensions already encode the conversion under test.
    from laserbeamsize.analysis import basic_beam_size
    y, x = np.mgrid[:512, :512]
    theta = .37
    dx, dy = x - 255.3, y - 253.7
    u = np.cos(theta) * dx + np.sin(theta) * dy
    v = -np.sin(theta) * dx + np.cos(theta) * dy
    q = 2 * ((u / 32.) ** 2 + (v / 24.) ** 2)
    pixels = q ** abs(order) * eval_genlaguerre(p, abs(order), q) ** 2 * np.exp(-q)
    if binning == 2:
        pixels = pixels.reshape(256, 2, 256, 2).mean(axis=(1, 3))
    cx, cy, major, minor, angle = basic_beam_size(pixels)
    frame = PreviewFrame(1, pixels, time.monotonic_ns(), f"binning-{binning}",
                         metadata={"source": "SP932U #test", "binning": binning})
    fit = BeamFit(1, cx, cy, major / 2., minor / 2., angle, valid=True,
                  boundary_kind="second_moment_d4sigma", reason="模拟LG二阶矩")
    return frame, fit


@pytest.mark.parametrize("p,order", [(0, 0), (0, 1), (0, -3), (1, 0), (1, 2)])
@pytest.mark.parametrize("binning", [1, 2])
def test_analytical_lg_modes_recover_known_envelope_radius(p, order, binning):
    frame, fit = frame_and_fit(p, order, binning)
    original = frame.pixels.copy()
    result = radius_readout(frame, fit, RadiusSettings(azimuthal_order=order, radial_order=p))
    assert result.valid
    assert result.major_um == pytest.approx(32 * 3.45, rel=.001)
    assert result.minor_um == pytest.approx(24 * 3.45, rel=.001)
    assert result.radius_um == pytest.approx(np.hypot(32, 24) / np.sqrt(2) * 3.45, rel=.001)
    assert frame.pixel_pitch_um is None and not frame.saturation_verified
    np.testing.assert_array_equal(frame.pixels, original)


def test_magnification_and_gaussian_mode_are_distinct_from_lg_order():
    frame, fit = frame_and_fit()
    gaussian = radius_readout(frame, fit, RadiusSettings("gaussian", 7, 3, magnification=2.))
    assert gaussian.major_um == pytest.approx(32 * 3.45 / 2)
    lg = radius_readout(frame, fit, RadiusSettings("lg", 7, 3, magnification=2.))
    assert gaussian.radius_um / lg.radius_um == pytest.approx(np.sqrt(14))


@pytest.mark.parametrize("binning", [1, 2])
def test_real_localizer_and_readout_agree_for_a_pure_lg01_frame(binning):
    from beamic_pro.beam_locator import SpotLocalizer
    frame, _ = frame_and_fit(order=1, binning=binning)
    rng = np.random.default_rng(7)
    pixels = frame.pixels / frame.pixels.max() * 3000 + 20 + rng.normal(0, .05, frame.shape)
    frame = replace(frame, pixels=pixels,
                    metadata=frame.metadata | {"preview_nominal_ceiling": 4095})
    fit = SpotLocalizer().fit(frame)
    assert fit.valid, fit.reason
    result = radius_readout(frame, fit, RadiusSettings(azimuthal_order=1))
    assert result.valid
    assert result.major_um == pytest.approx(32 * 3.45, rel=.02)
    assert result.minor_um == pytest.approx(24 * 3.45, rel=.02)


def test_invalid_geometry_and_unknown_camera_cannot_become_waist_measurements():
    frame, fit = frame_and_fit()
    assert not radius_readout(frame, replace(fit, valid=False, reason="饱和")).valid
    assert not radius_readout(frame, replace(fit, boundary_kind="relative_intensity")).valid
    unknown = replace(frame, metadata={"source": "another camera", "binning": 2})
    assert not radius_readout(unknown, fit).valid


def test_bottom_bar_recomputes_persists_and_does_not_control_camera(application, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    frame, fit = frame_and_fit(binning=2)
    class CameraGuard:
        def command(self, *args, **kwargs):
            raise AssertionError("Changing a radius display must not control the CCD")
        def close(self):
            pass
    window = Window(tmp_path)
    window.show()  # The test platform is offscreen; enable real Qt focus handling.
    try:
        window.auto_exposure_input.setChecked(False)
        window.source = CameraGuard()
        window.last_frame = window.last_fit_frame = frame
        window.last_fit = fit
        window.view.overlays(fit)
        window.view.toggle_fixed_circle()
        capture = window.capture = object()
        window.refresh_radius_readout()
        base = window.radius_readout.radius_um
        window.lg_order_input.setValue(-3)
        assert window.radius_readout.radius_um == pytest.approx(base / 2)
        assert "μm" in window.fit_label.text() and " px" not in window.fit_label.text()
        assert "l=-3" in window.fit_label.text()
        window.lg_radial_input.setValue(1)
        assert window.radius_readout.radius_um == pytest.approx(base / np.sqrt(6))
        window.radius_magnification_input.setValue(2.)
        assert window.radius_readout.radius_um == pytest.approx(base / np.sqrt(6) / 2.)
        window.lg_order_input.setFocus()
        application.processEvents()
        assert application.focusWidget() is window.lg_order_input
        QTest.keyClick(window.lg_order_input, Qt.Key.Key_Up)
        assert window.lg_order_input.value() == -2
        assert window.capture is capture and window.view.fixed_fit is fit
        assert not window.pending_exposure and not window.exposure.enabled
        assert window.last_frame is frame and frame.pixel_pitch_um is None
    finally:
        window.close()
    reopened = Window(tmp_path)
    try:
        assert reopened.lg_order_input.value() == -2
        assert reopened.lg_radial_input.value() == 1
        assert reopened.radius_magnification_input.value() == 2.
        reopened.radius_mode_input.setCurrentIndex(1)
        assert not reopened.lg_order_input.isEnabled() and not reopened.lg_radial_input.isEnabled()
    finally:
        reopened.close()


def test_expired_or_changed_exposure_never_reuses_a_former_radius(application, tmp_path):
    frame, fit = frame_and_fit()
    window = Window(tmp_path)
    try:
        window.last_frame = window.last_fit_frame = frame
        window.last_fit = fit
        window.refresh_radius_readout()
        assert window.radius_readout.valid
        window.last_frame = replace(frame, exposure_epoch=1)
        window.refresh_radius_readout()
        assert not window.radius_readout.valid and "条件已改变" in window.fit_label.text()
        window.last_frame = frame
        window.last_fit_frame = replace(frame, received_ns=time.monotonic_ns() - 3_000_000_000)
        window.refresh_radius_readout()
        assert not window.radius_readout.valid and "超过2秒" in window.fit_label.text()
        window.invalidate_live_fit()
        assert not window.radius_readout.valid
    finally:
        window.close()


@pytest.mark.parametrize("change", [{"azimuthal_order": 1.5}, {"azimuthal_order": True},
                                   {"radial_order": -1}, {"magnification": 0}, {"pixel_preset": "unknown"}])
def test_invalid_saved_parameters_fall_back_to_safe_defaults(tmp_path, change):
    values = vars(RadiusSettings()) | change
    path = tmp_path / "radius-settings.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    assert RadiusSettings.load(path) == RadiusSettings()
