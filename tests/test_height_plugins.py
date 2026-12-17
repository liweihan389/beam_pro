import sys
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from beamic_sdk import BeamFit, Host
from conftest import image_frame, point

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT/'plugins/double_height'))
sys.path.insert(0, str(ROOT/'plugins/level'))
from height_math import targets, validate_geometry, verify_reference
from double_height_plugin import DoubleHeightPlugin
from level_math import ratio_target, verify_height_difference
from level_plugin import LevelPlugin


def test_ratio_only_target_for_unequal_distances_and_arbitrary_tilts():
    rng = np.random.default_rng(42)
    for _ in range(200):
        near = rng.uniform(1, 1000)
        r = rng.uniform(1.1, 20)
        far = r*near
        offset, tilt = rng.uniform(-50, 50), rng.uniform(-.02, .02)
        y1, y2 = offset+near*tilt, offset+far*tilt
        result = ratio_target(r, y1, y2, 0, 0, 3.45, 0, 0, 0, draws=2)
        assert result['y_px'] == pytest.approx(offset, abs=1e-10)
        correction = (result['y_px']-y2)/far
        assert y1+near*correction == pytest.approx(offset, abs=1e-10)
        assert 'tilt_mrad' not in result


@pytest.mark.parametrize('ratio,pct', [(1, 0), (.5, 0), (1.01, 2), (np.inf, 0)])
def test_unreliable_ratio_is_rejected(ratio, pct):
    with pytest.raises(ValueError):
        ratio_target(ratio, 1, 1, 0, 0, 3.45, ratio_pct=pct)


def test_height_acceptance_keeps_mechanical_uncertainty():
    assert verify_height_difference(20, 20, 0, 0, 3.45)['passed']
    assert not verify_height_difference(20, 20, 0, 0, 3.45, height_tolerance_mm=.1)['passed']
    p = LevelPlugin(Host(lambda e: None))
    p.on_activate()
    fields = {f['id'] for f in p.fields()}
    assert 'distance_ratio' in fields and not fields & {'near_mm', 'far_mm', 'wavelength_nm', 'collimate_enabled'}


def test_two_mirrors_correct_both_planes_in_vertical_ray_model():
    rng = np.random.default_rng(83)
    for _ in range(500):
        length = rng.uniform(20, 1000)
        near = rng.uniform(0, 1000)
        far = near+rng.uniform(20, 2000)
        ref, intercept, slope = rng.uniform(-100, 100, 3)
        y1, y2 = ref+intercept+near*slope, ref+intercept+far*slope
        t = targets(length, near, far, ref, y1, y2)
        assert y2+far*t['m2_deflection_px_per_mm'] == pytest.approx(t['intermediate_y'], abs=1e-8)
        for z, y in [(near, y1), (far, y2)]:
            corrected = y+z*t['m2_deflection_px_per_mm']+(z+length)*t['m1_deflection_px_per_mm']
            assert corrected == pytest.approx(ref, abs=1e-8)


@pytest.mark.parametrize('geometry', [(0, 10, 20), (10, 20, 10), (10, -1, 20), (np.nan, 0, 20)])
def test_bad_double_geometry_rejected(geometry):
    with pytest.raises(ValueError):
        validate_geometry(*geometry)


def prepare_double():
    events = []
    p = DoubleHeightPlugin(Host(events.append))
    p.on_activate()
    p.shape = (480, 640)
    p.on_action('configure', {'pixel_pitch_um': 20})
    for stage, center in [('reference', (300, 200)), ('far', (410, 218)), ('near', (130, 210))]:
        assert p.stage == stage
        p.on_action('record', {})
        p.on_measurement(point('double-height-'+stage, center, radius=12))
    assert p.stage == 'move_far'
    return p, events


def guide(p, stage, y, first_id):
    assert p.stage == stage
    for i in range(3):
        f = image_frame(shape=(480, 640), frame_id=first_id+i)
        f.metadata.update(measurement_stable=True, quantitative_ready=True)
        fit = BeamFit(f.frame_id, 600, y, 20, 12, 0, 3200, 12, .001, 0, True, '有效')
        p.on_frame(f, fit)
    assert p.reached


def test_double_workflow_one_reference_vertical_freedom_and_two_plane_verification():
    p, events = prepare_double()
    assert list(p.records) == ['reference', 'far', 'near']
    p.on_action('at_far', {})
    guide(p, 'm2', p.targets['intermediate_y'], 1)
    shapes = [e for e in events if e['type']=='overlay'][-1]['shapes']
    assert all(s['kind']=='horizontal_line' for s in shapes)
    p.on_action('confirm_near', {})
    guide(p, 'm1', p.targets['final_y'], 4)
    p.on_action('confirm_far', {})
    for stage, x in [('verify_far', 500), ('verify_near', 80)]:
        assert p.stage == stage
        p.on_action('record', {})
        p.on_measurement(point('double-height-'+stage, (x, 200)))
    assert p.stage == 'done' and p.result['passed']
    assert len(p.records) == 5  # reference recorded exactly once


def test_double_does_not_accept_duplicate_stale_or_unverified_frames():
    p, _ = prepare_double()
    p.on_action('at_far', {})
    f = image_frame(shape=(480, 640), frame_id=1)
    f.metadata.update(measurement_stable=True, quantitative_ready=True)
    fit = BeamFit(1, 320, p.targets['intermediate_y'], 20, 12, 0, 3200, 12, .001, 0, True, '有效')
    p.on_frame(f, fit)
    for _ in range(5):
        p.on_frame(f, fit)
    assert p.arrivals == 1 and not p.reached
    p.on_frame(replace(f, frame_id=2, exposure_verified=False), replace(fit, frame_id=2))
    assert p.arrivals == 0
    p.on_frame(replace(f, frame_id=3), fit)
    assert not p.reached and p.arrivals == 0
    p.on_frame(replace(f, frame_id=4, coordinate_key='new'), replace(fit, frame_id=4))
    assert p.stage == 'setup' and not p.records


def test_double_failure_outside_target_and_engineering_budget():
    p, _ = prepare_double()
    r = p.records['reference']
    assert not verify_reference(p.settings, r, point('n', (200, 200)), point('f', (200, 250)))['passed']
    p.settings['height_tol_mm'] = .1
    assert not verify_reference(p.settings, r, r, r)['passed']
    p.records['near'] = point('near', (200, 400))
    p.calculate()
    assert p.stage == 'outside'


def test_ui_image_area_collapses_and_retains_plugin_parameters(application, tmp_path):
    from beamic_pro.app import Window
    w = Window(tmp_path)
    w.show()
    try:
        application.processEvents()

        expanded_width = w.view.width()
        initial_height = w.view.height()
        assert not w.capture_options.button.isChecked()
        assert not w.image_details.button.isChecked()
        w.tabs.setCurrentWidget(w.collimation_panel)
        application.processEvents()
        assert w.tabs.width() <= 480
        assert w.view.width() >= expanded_width-5
        w.sidebar_button.click()
        application.processEvents()
        assert w.tabs.isHidden() and w.view.width() >= expanded_width+250
        w.capture_options.button.click()
        application.processEvents()
        assert w.view.height() < initial_height
        w.fps_input.setValue(37)
        w.capture_options.button.click()
        w.sidebar_button.click()
        application.processEvents()
        assert w.fps_input.value() == 37 and not w.tabs.isHidden()
    finally:
        w.close()
        application.processEvents()


def test_double_height_full_ui_process_and_simulated_mirror_controls(application, tmp_path):
    from PySide6.QtWidgets import QPushButton
    from beamic_pro.app import Window
    w = Window(tmp_path, demo=True)
    w.show()

    def state():
        return w.plugin_states.get('double_height', {}).get('data', {})

    def wait(predicate, timeout=15):
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            application.processEvents()
            if predicate():
                return
            time.sleep(.004)
        raise AssertionError(str(state())+w.log.toPlainText())

    panel = w.double_height_panel
    try:
        wait(lambda: w.capture_ready and w.exposure.state.stable)
        panel.buttons['activate'].click()
        wait(lambda: 'configure' in panel.buttons and panel.controls['pixel_pitch_um'].value()==20
             and w.last_frame.coordinate_key.startswith('sim-double-height') and w.exposure.state.stable)
        panel.buttons['configure'].click()
        wait(lambda: state().get('stage')=='reference')
        for stage, next_stage in [('reference', 'far'), ('far', 'near'), ('near', 'move_far')]:
            assert state()['stage']==stage
            panel.buttons['record'].click()
            wait(lambda: state().get('stage')==next_stage)
        panel.buttons['at_far'].click()
        wait(lambda: state().get('stage')=='m2')
        buttons = w.double_height_demo.findChildren(QPushButton)
        down = next(b for b in buttons if b.text()=='光斑下移')
        up = next(b for b in buttons if b.text()=='光斑上移')
        for _ in range(82):
            down.click()
        wait(lambda: state().get('reached'))
        panel.buttons['confirm_near'].click()
        wait(lambda: state().get('stage')=='m1')
        w.double_height_mirror.setCurrentIndex(1)
        for _ in range(95):
            up.click()
        wait(lambda: state().get('reached'))
        panel.buttons['confirm_far'].click()
        wait(lambda: state().get('stage')=='verify_far')
        for next_stage in ['verify_near', 'done']:
            panel.buttons['record'].click()
            wait(lambda: state().get('stage')==next_stage)
        assert state()['result']['passed']
        assert state()['recorded']==['reference', 'far', 'near', 'verify_far', 'verify_near']
        w.stop_plugin('double_height')
        assert not w.source.double_height_mode
    finally:
        w.close()
        application.processEvents()


@pytest.mark.parametrize('version,builtin', [('0.1.0', True), ('0.3.0', False), ('unknown', True)])
def test_old_installed_combined_plugin_cannot_shadow_new_height_workflow(application, tmp_path, version, builtin):
    from beamic_pro.app import Window
    w = Window(tmp_path)
    try:
        manifest = dict(w.catalog['level']['manifest'], version=version)
        w.store._commit(dict(environment=None, plugins={'level': dict(manifest=manifest, path='old-level')}))
        w.reload_plugins()
        assert w.catalog['level']['builtin'] == builtin
    finally:
        w.close()
        application.processEvents()
