import time
from types import SimpleNamespace

import pytest

from beamic_pro.app import Window
from beamic_pro.preview import PreviewFrame
from conftest import image_frame


def wait(application, predicate, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(.004)
    assert predicate()


@pytest.mark.parametrize('identity', ['level', 'waist', 'collimation', 'double_height'])
@pytest.mark.parametrize('connected', [False, True])
def test_real_worker_can_configure_without_quantitative_frames(application, tmp_path, monkeypatch, identity, connected):
    window = Window(tmp_path)
    modes = []
    monkeypatch.setattr(window, 'measurement_mode', lambda: modes.append(True))
    try:
        if connected:
            window.source = SimpleNamespace(close=lambda: None)
            window.capabilities = {'source': 'SP932U #test', 'preview_only': True,
                                   'exposure_control': True, 'preview_exposure_owned': True}
            original = image_frame()
            window.last_frame = PreviewFrame(1, original.pixels.copy(), time.monotonic_ns(), 'preview')
            window.last_frame_ns = time.monotonic_ns()
        panel = window.plugin_panels[identity]
        # Exercise both panel and library entry paths.
        if connected:
            assert window.activate(identity)
        else:
            panel.buttons['activate'].click()
        wait(application, lambda: 'configure' in panel.buttons)
        panel.controls['pixel_pitch_um'].setValue(6.9)
        if identity == 'collimation':
            panel.controls['coupler_confirmed'].setChecked(True)
        panel.buttons['configure'].click()
        wait(application, lambda: 'record' in panel.buttons)
        state = window.plugin_states[identity]['data']
        assert state['settings']['pixel_pitch_um'] == 6.9
        assert not state['waiting']
        assert not modes  # Opening/configuring must leave preview capture alone.
        panel.buttons['record'].click()
        wait(application, lambda: '记录未开始' in window.capture_label.text())
        assert not state['waiting'] and window.capture is None
        assert state['settings']['pixel_pitch_um'] == 6.9
        assert 'record' in panel.buttons
        message = panel.measurement_status.text()
        if connected:
            assert '逐帧曝光关联尚未验证' in message
            assert '饱和量程尚未验证' in message
            assert '曝光预检报告' in message
            assert not window.last_frame.exposure_verified
        else:
            assert '未连接相机' in message
        # A subsequent plugin panel update must not erase the host explanation.
        window.plugin_event(identity, window.plugin_states[identity])
        assert panel.measurement_status.text() == message
    finally:
        window.close()
        application.processEvents()


def test_direct_request_cannot_bypass_preview_checks_and_status_recovers(application, tmp_path):
    window = Window(tmp_path)
    try:
        original = image_frame()
        window.source = SimpleNamespace(close=lambda: None)
        window.last_frame = PreviewFrame(1, original.pixels.copy(), time.monotonic_ns(), 'preview')
        window.last_frame_ns = time.monotonic_ns()
        # Even stale host readiness cannot promote a preview frame.
        window.capture_ready = True
        window.plugins['level'] = SimpleNamespace(close=lambda: None)
        window.interactive = 'level'
        window.plugin_event('level', {'type': 'measurement_request', 'role': 'level-near'})
        assert window.capture is None
        assert '逐帧曝光关联' in window.capture_label.text()
        assert not window.level_panel.measurement_status.isHidden()
        # A verified source may start recording; exposure stabilization remains
        # the responsibility of Capture and the existing per-frame checks.
        window.last_frame = original
        window.capabilities = {'simulated': True}
        window.exposure.state.stable = False
        assert window.allow_plugin_record('level')
        window.refresh_plugin_readiness()
        assert window.level_panel.measurement_status.isHidden()
        window.last_frame_ns -= 3_000_000_000
        assert not window.allow_plugin_record('level')
        assert '超过2秒' in window.level_panel.measurement_status.text()
    finally:
        window.close()
        application.processEvents()


def test_verified_plugin_defers_camera_mode_change_until_record(application, tmp_path, monkeypatch):
    window = Window(tmp_path)
    sent, modes = [], []
    try:
        window.source = SimpleNamespace(close=lambda: None)
        window.last_frame = image_frame()
        window.last_frame_ns = time.monotonic_ns()
        window.capabilities = {'simulated': True}
        window.capture_ready = True
        window.plugins['level'] = SimpleNamespace(send=sent.append, close=lambda: None)
        window.interactive = 'level'
        monkeypatch.setattr(window, 'measurement_mode', lambda: modes.append(True))
        window.plugin_event('level', {'type': 'measurement_mode'})
        window.panel_action('level', 'configure', {'near_mm': 123})
        assert not modes and sent[-1]['values']['near_mm'] == 123
        window.panel_action('level', 'record', {})
        assert modes == [True] and sent[-1]['action'] == 'record'
        window.format_switching = True
        window.panel_action('level', 'record', {})
        assert len(sent) == 2
        assert '采集格式正在切换' in window.level_panel.measurement_status.text()
    finally:
        window.close()
        application.processEvents()
