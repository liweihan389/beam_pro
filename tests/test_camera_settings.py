import json
import time

from beamic_pro.camera_settings import CameraSettings
from beamic_pro.app import Window


def test_default_binning_and_opt_in_full_measurement_persist(tmp_path):
    path = tmp_path / "camera-settings.json"
    settings = CameraSettings.load(path)
    assert not settings.measurement_full_frame
    assert settings.format_for_mode(True) == settings.format_for_mode(False) == "binning"
    CameraSettings(True).save(path)
    loaded = CameraSettings.load(path)
    assert loaded.format_for_mode(True) == "full"
    assert loaded.format_for_mode(False) == "binning"
    path.write_text(json.dumps({"measurement_full_frame": "false"}), encoding="utf-8")
    assert CameraSettings.load(path) == CameraSettings()


def pump_until(application, condition):
    deadline = time.monotonic() + 3
    while not condition() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(.003)
    assert condition()


def test_checkbox_policy_survives_restart(application, tmp_path):
    window = Window(tmp_path)
    try:
        assert not window.full_frame_measurement_input.isChecked()
        assert window.desired_camera_format() == "binning"
        window.full_frame_measurement_input.setChecked(True)
        assert window.desired_camera_format() == "full"
        window.mode.setCurrentIndex(1)
        assert window.desired_camera_format() == "binning"
    finally:
        window.close()
    reopened = Window(tmp_path)
    try:
        assert reopened.full_frame_measurement_input.isChecked()
        assert reopened.desired_camera_format() == "full"
    finally:
        reopened.close()


def test_format_switch_is_async_clears_old_coordinates_and_reconciles_latest_choice(application, tmp_path, monkeypatch):
    import beamic_pro.app as app_module
    calls = []
    class FakeBridge:
        def command(self, name, **values):
            assert name == "set_format"
            calls.append(values['format'])
            time.sleep(.04)
            factor = 2 if values['format'] == 'binning' else 1
            return {'expected_width': 2048 // factor, 'expected_height': 1536 // factor}
        def close(self):
            pass
    monkeypatch.setattr(app_module, 'BridgeClient', FakeBridge)
    window = Window(tmp_path)
    try:
        window.source = FakeBridge()
        window.applied_camera_format = 'binning'
        window.analyzer_stop.set()
        window.analyzer.join()
        window.view.selection = (1, 2, 30, 40)
        window.capture = object()
        window.jobs.put('old fit')
        previous_generation = window.selection_generation
        window.full_frame_measurement_input.setChecked(True)
        assert window.format_switching
        assert window.view.selection is None and window.capture is None
        assert window.jobs.take() is None
        assert window.selection_generation > previous_generation
        # Change the target while the first command is still executing. The
        # second change must win without concurrent vendor control calls.
        window.mode.setCurrentIndex(1)
        pump_until(application, lambda: calls == ['full', 'binning'] and not window.format_switching)
        assert window.applied_camera_format == 'binning'
    finally:
        window.close()
