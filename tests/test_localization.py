import math
from dataclasses import replace

import numpy as np
import pytest
from beamic_sdk import BeamFit

from beamic_pro.fitting import FitSettings, fit_beam
from beamic_pro.localization import AdaptiveLocalizer, block_mean, choose_software_n, restore_fit, strict_max_n
from beamic_pro.validation import clean_case, showcase_cases


def test_block_means_and_center_mapping():
    image = np.arange(80).reshape(8, 10)
    assert np.array_equal(block_mean(image, 2), np.array([[image[y:y+2, x:x+2].mean() for x in range(0, 10, 2)] for y in range(0, 8, 2)]))
    fit = BeamFit(1, 2.2, 3.4, 7, 5, boundary_center_x=2.2, boundary_center_y=3.4,
                  area_center_x=2, area_center_y=3, background_origin=10,
                  background_slope_x=2, background_slope_y=3)
    mapped = restore_fit(fit, (11, 23), 4, (11, 23, 90, 100))
    assert np.allclose(mapped.center, [11 + 4*(2.2+.5)-.5, 23 + 4*(3.4+.5)-.5])
    assert mapped.radius_minor == 20 and mapped.radius_major == 28
    assert np.isclose(mapped.background_origin + mapped.background_slope_x*mapped.center_x + mapped.background_slope_y*mapped.center_y,
                      10 + 2*2.2 + 3*3.4)


def test_mapped_coordinates_reach_fixed_circle_link_and_plugin_target(application):
    from PySide6.QtWidgets import QGraphicsEllipseItem
    from beamic_pro.view import BeamView
    reference = restore_fit(BeamFit(1, 5.2, 6.3, 10, 8, valid=True,
                                   boundary_center_x=5.2, boundary_center_y=6.3),
                            (31, 47), 8, (31, 47, 300, 300))
    current = replace(reference, frame_id=2, center_x=reference.center_x+17,
                      center_y=reference.center_y+23)
    view = BeamView()
    try:
        view.overlays(reference)
        view.toggle_fixed_circle()
        view.set_fixed_display(True, True)
        view.overlays(current, [{'kind': 'target', 'x': current.center_x, 'y': current.center_y}])
        line = next(item for item in view.items if item.data(0) == 'center_link').line()
        assert (line.x1(), line.y1()) == tuple(reference.boundary_center)
        assert (line.x2(), line.y2()) == tuple(current.center)
        positions = [(item.pos().x(), item.pos().y()) for item in view.items if isinstance(item, QGraphicsEllipseItem)]
        assert tuple(reference.boundary_center) in positions and tuple(current.center) in positions
    finally:
        view.close()


def test_strict_integer_edges_and_native_examples():
    for n in range(1, 9):
        assert strict_max_n(14.5*n) == n-1
        assert strict_max_n(np.nextafter(14.5*n, np.inf)) <= n
    assert strict_max_n(100/3.45) == 1
    assert strict_max_n(1000/3.45) == 8
    assert strict_max_n(100/3.45, .03) == 1


def test_hysteresis_never_holds_unsafe_coarse_sampling():
    settings = FitSettings()
    edge = 14.5*4/(1-settings.sampling_margin)
    assert choose_software_n(edge*1.01, 1, settings) == 4
    assert choose_software_n(edge*1.01, 1, settings, previous=3) == 3
    assert choose_software_n(edge*1.06, 1, settings, previous=3) == 4
    assert choose_software_n(edge*.99, 1, settings, previous=4) == 3
    assert choose_software_n(1000/3.45, 2, settings) == 4
    assert choose_software_n(100/3.45, 2, settings) == 1  # unavailable native-1 must subsequently fail sampling


def test_bright_small_island_is_not_a_multi_spot_veto():
    original = clean_case(radii=(33, 23), center=(150, 120)).frame
    pixels = original.pixels.copy()
    pixels[20:25, 20:25] += 900
    frame = replace(original, pixels=pixels)
    before = fit_beam(frame)
    assert before.valid
    after = AdaptiveLocalizer().fit(frame)
    assert after.valid


@pytest.mark.parametrize('case', showcase_cases(), ids=lambda c: c.name)
def test_original_validity_rules(case):
    selection=(90,65,160,175) if case.name=='separated_pair' else None
    original = fit_beam(case.frame,selection)
    localizer = AdaptiveLocalizer()
    fit = localizer.fit(case.frame,selection)
    assert fit.valid == original.valid, (case.name, fit.reason, original.reason)
    if original.valid:
        assert np.linalg.norm(fit.center - original.center) < .6
        assert 2*fit.radius_minor/localizer.last_timing.software_n > 14.5
        # No original defect warning is lost by block averaging.
        assert set(original.warnings) <= set(fit.warnings)


def test_selection_switch_loss_and_recovery():
    case = next(c for c in showcase_cases() if c.name == 'separated_pair')
    localizer = AdaptiveLocalizer()
    assert localizer.fit(case.frame).valid
    left = localizer.fit(case.frame, (90, 65, 160, 175))
    right = localizer.fit(case.frame, (160, 65, 230, 175))
    assert left.valid and right.valid
    assert right.center_x > left.center_x + 35
    dark = next(c for c in showcase_cases() if c.name == 'dark')
    assert not localizer.fit(dark.frame).valid
    assert localizer.previous_n is None
    assert localizer.fit(clean_case().frame).valid


@pytest.mark.parametrize('angle', [0., .3, .7, 1.1, 1.5])
def test_hardware_sampling_cannot_be_undone(angle):
    minor = 100/3.45/2
    case = clean_case(radii=(minor*1.4, minor), angle=angle, center=(150.3, 115.7), noise=.3)
    pixels = block_mean(case.frame.pixels, 2)
    frame = replace(case.frame, pixels=pixels, metadata={'binning': 2})
    localizer = AdaptiveLocalizer()
    fit = localizer.fit(frame)
    assert not fit.valid and '采样不足' in fit.reason
    native = localizer.fit(case.frame)
    assert native.valid and localizer.last_timing.native_n == 1


def test_exact_threshold_persists_on_other_settings(application, tmp_path):
    from beamic_pro.app import Window
    window = Window(tmp_path)
    try:
        window.exact_boundary()
        window.center_input.setCurrentIndex(1)
        window.sampling_margin_input.setValue(4)
        assert window.fit_settings.boundary_fraction == math.exp(-2)
        assert window.fit_settings.sampling_margin == .04
    finally:
        window.close()
