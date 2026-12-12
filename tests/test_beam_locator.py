import math
from dataclasses import replace

import numpy as np
import pytest

from beamic_pro.beam_locator import LaserBeamLocalizer, SpotLocalizer
from beamic_pro.fitting import FitSettings
from beamic_pro.preview import PreviewFrame
from beamic_pro.validation import clean_case, showcase_cases


@pytest.mark.parametrize('angle', [-1.2, -.4, .2, .9])
def test_upstream_centroid_diameters_and_y_down_angle(angle):
    case = clean_case(angle=angle, radii=(36, 24), center=(158.37, 117.21), noise=.5)
    result = LaserBeamLocalizer().fit(case.frame)
    assert result.valid, result.reason
    assert result.center_mode == 'intensity' and result.boundary_kind == 'second_moment_d4sigma'
    np.testing.assert_allclose(result.center, case.center, atol=.06)
    np.testing.assert_allclose([result.radius_major, result.radius_minor], [36,24], rtol=.015)
    assert abs((result.angle_rad-angle+math.pi/2)%math.pi-math.pi/2) < .012


def test_geometric_algorithm_is_never_called_or_automatically_used_on_failure(monkeypatch):
    import beamic_pro.localization as geometry
    def forbidden(*args, **kwargs):
        raise AssertionError('Old geometric fitting was called')
    monkeypatch.setattr(geometry, 'fit_beam', forbidden)
    locator = SpotLocalizer()
    assert locator.fit(clean_case().frame).valid
    dark = clean_case(amplitude=0).frame
    assert not locator.fit(dark).valid
    assert locator.geometry is None
    assert locator.diagnostics()['algorithm'] == 'laserbeamsize'


def test_geometry_remains_an_explicit_alternative():
    locator = SpotLocalizer()
    result = locator.fit(clean_case().frame, settings=FitSettings(algorithm='geometry'))
    assert result.valid and result.center_mode == 'boundary'
    assert locator.geometry is not None
    assert locator.diagnostics()['algorithm'] == 'geometry'


@pytest.mark.parametrize('name', ['dark','clipped','saturated','donut'])
def test_invalid_raw_conditions_stop_default_measurement(name):
    case = next(c for c in showcase_cases() if c.name == name)
    result = LaserBeamLocalizer().fit(case.frame)
    assert not result.valid, (name, result.reason)


def test_separated_spots_use_upstream_moments_without_a_multi_spot_veto():
    case=next(c for c in showcase_cases() if c.name=='separated_pair')
    fit=LaserBeamLocalizer().fit(case.frame)
    assert fit.valid, fit.reason
    assert 155 < fit.center_x < 175
    assert '多光斑' not in fit.reason and '窗口外' not in fit.reason


def test_selection_coordinates_and_original_pixels_are_preserved():
    frame = clean_case(center=(158.37,117.21), noise=.5).frame
    original = frame.pixels.copy()
    locator = LaserBeamLocalizer()
    a = locator.fit(frame)
    b = locator.fit(frame, (45,20,275,220))
    assert a.valid and b.valid
    np.testing.assert_allclose(a.center, b.center, atol=.1)
    np.testing.assert_array_equal(frame.pixels, original)
    assert locator.last_timing.software_n == 1


def test_preview_moments_do_not_certify_exposure_or_saturation():
    frame = clean_case().frame
    preview = PreviewFrame(frame.frame_id, frame.pixels, frame.received_ns, frame.coordinate_key)
    fit = LaserBeamLocalizer().fit(preview)
    assert fit.valid and '预览' in fit.reason
    assert preview.full_scale is None and preview.exposure_us is None
    assert not preview.exposure_verified and not preview.saturation_verified


def test_default_migrates_old_settings_and_manual_choice_persists(application, tmp_path):
    import json
    from beamic_pro.app import Window
    (tmp_path/'spot-settings.json').write_text(json.dumps({'center_mode':'area','boundary_fraction':.135}))
    window = Window(tmp_path)
    try:
        assert window.fit_settings.algorithm == 'laserbeamsize'
        assert not window.center_input.isEnabled()
        window.algorithm_input.setCurrentIndex(1)
        assert window.fit_settings.algorithm == 'geometry' and window.center_input.isEnabled()
    finally:
        window.close()
    reopened = Window(tmp_path)
    try:
        assert reopened.fit_settings.algorithm == 'geometry'
    finally:
        reopened.close()
