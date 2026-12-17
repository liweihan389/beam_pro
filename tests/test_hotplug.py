import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from beamic_pro.app import Window
from beamic_pro.bridge_client import BridgeClient
from beamic_pro.camera_settings import CameraSettings
from conftest import image_frame


def wait(app, condition):
    deadline = time.monotonic()+4
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.003)
    assert condition()


class Source:
    process = SimpleNamespace(poll=lambda: None)
    closed = False

    def close(self):
        self.closed = True


def test_hotplug_default_persists_without_resetting_full_frame(application, tmp_path):
    w = Window(tmp_path)
    try:
        assert w.hotplug_input.isChecked()
        w.hotplug_input.setChecked(False)
        w.full_frame_measurement_input.setChecked(True)
        assert CameraSettings.load(w.camera_settings_path) == CameraSettings(True, False)
    finally:
        w.close()


def test_live_pause_and_pending_control_do_not_trigger_reconnect(application, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(BridgeClient, 'discover', lambda *args: calls.append(args))
    w = Window(tmp_path)
    try:
        w.bridge_paths = (Path('bridge.exe'), Path('profile.json'))
        w.source = Source()
        w.last_frame_ns = time.monotonic_ns()
        w.poll_hotplug()
        assert not calls
        w.last_frame_ns -= 4_000_000_000
        w.hotplug_suspended = True
        w.poll_hotplug()
        w.hotplug_suspended = False
        w.pending_exposure = True
        w.poll_hotplug()
        assert not calls and not w.source.closed
    finally:
        w.close()


def test_disconnect_discards_measurement_and_connects_only_new_camera(application, tmp_path, monkeypatch):
    scans, connections = [], []
    def discover(*args):
        scans.append(args)
        return {'available_sources':['SP932U #new']}
    monkeypatch.setattr(BridgeClient, 'discover', discover)
    w = Window(tmp_path)
    source = Source()
    try:
        w.bridge_paths = (Path('bridge.exe'), Path('profile.json'))
        w.preferred_camera = 'SP932U #old'
        w.source = source
        w.last_frame_ns = time.monotonic_ns()-4_000_000_000
        w.capture_ready = True
        w.capture = object()
        w.last_good_fit = object()
        w.view.set_image(image_frame())
        w.view.selection = (1, 2, 30, 40)
        monkeypatch.setattr(w, 'connect_bridge', lambda *a, **k: connections.append(k['selected_source']))
        w.poll_hotplug()
        w.poll_hotplug()
        assert not w.capture_ready and w.capture is None and w.last_good_fit is None
        assert w.view.selection is None and not w.exposure.state.stable
        assert w.view.rendered_frame is None and w.view.image_item.pixmap().isNull()
        wait(application, lambda: bool(connections))
        assert source.closed and len(scans) == 1
        assert connections == ['SP932U #new']
    finally:
        w.close()


@pytest.mark.parametrize('candidates,expected', [([], None), (['BeamMaker', 'FileConsole'], None), (['A', 'B'], None), (['old', 'B'], 'old')])
def test_discovery_waits_or_requires_choice_and_prefers_explicit_previous_camera(application, tmp_path, monkeypatch, candidates, expected):
    w = Window(tmp_path)
    connections = []
    try:
        w.bridge_paths = (Path('bridge.exe'), Path('profile.json'))
        w.preferred_camera = 'old'
        monkeypatch.setattr(w, 'connect_bridge', lambda *a, **k: connections.append(k['selected_source']))
        w.operation({'kind':'hotplug_scan','generation':w.source_generation,'report':{'available_sources':candidates}})
        assert connections == ([expected] if expected else [])
        if candidates == ['A', 'B']:
            assert w.hotplug_suspended and not w.hotplug_camera_input.isHidden()
            w.hotplug_camera_input.setCurrentText('B')
            w.connect_detected_camera()
            assert connections == ['B']
        if not candidates:
            assert w.hotplug_next_check > time.monotonic()
        connections.clear()
        w.operation({'kind':'hotplug_scan','generation':w.source_generation-1,'report':{'available_sources':['wrong']}})
        assert not connections
    finally:
        w.close()


def test_discovery_subprocess_never_starts_capture_and_handles_sdk_error(monkeypatch):
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'type':'sources','available_sources':['A']}))
    monkeypatch.setattr('beamic_pro.bridge_client.subprocess.run', run)
    assert BridgeClient.discover(Path('bridge.exe'), Path('profile.json'))['available_sources'] == ['A']
    assert commands == [['bridge.exe','--profile','profile.json','--list-sources']]
    monkeypatch.setattr('beamic_pro.bridge_client.subprocess.run', lambda *a, **k: SimpleNamespace(returncode=1, stdout='{"type":"error","message":"unavailable"}'))
    with pytest.raises(RuntimeError, match='unavailable'):
        BridgeClient.discover(Path('bridge.exe'), Path('profile.json'))


def test_new_source_uses_private_profile_and_cannot_reuse_prior_verification(application, tmp_path, monkeypatch):
    import beamic_pro.app as app_module
    profiles = []
    class FakeBridge(Source):
        def __init__(self, executable, profile, callback):
            profiles.append(profile)
            self.capabilities = {'source':'new', 'exposure_control':True,
                                 'minimum_us':14, 'maximum_us':400000, 'step_us':10,
                                 'current_exposure_setting_us':1000, 'diagnostics':{},
                                 'camera_format':{'configured':False}, 'preview_only':True}
        def synchronize_clock(self):
            pass
        def command(self, *a, **k):
            return {}
        def set_rate(self, *a):
            pass
    monkeypatch.setattr(app_module, 'BridgeClient', FakeBridge)
    profile = tmp_path / 'original.json'
    original = {'sourceName':'old', 'verifiedForSource':'old', 'frameExposureVerified':True}
    profile.write_text(json.dumps(original), encoding='utf-8')
    w = Window(tmp_path / 'state')
    try:
        w.control_report = {'source':'old','status':'ready'}
        w.connect_bridge(Path('bridge.exe'), profile, selected_source='new')
        wait(application, lambda: w.source is not None)
        assert not w.bridge_connecting and not w.capture_ready and w.control_report is None
        assert json.loads(profile.read_text()) == original
        used = json.loads(profiles[0].read_text())
        assert used['sourceName'] == 'new' and used['verifiedForSource'] == 'old'
        assert profiles[0] != profile
    finally:
        w.close()


def test_unrelated_error_cannot_start_a_second_connect(application, tmp_path):
    w = Window(tmp_path)
    try:
        w.bridge_connecting = True
        w.operation({'kind':'error','message':'plugin failed'})
        assert w.bridge_connecting
        w.operation({'kind':'error','message':'connection failed','connection_error':True})
        assert not w.bridge_connecting
    finally:
        w.close()
