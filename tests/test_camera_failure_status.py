import time

from beamic_pro.app import Window
from beamic_pro.preview import PreviewFrame
from conftest import image_frame


def test_control_error_visible_without_any_following_frame(application,tmp_path):
    window = Window(tmp_path)
    try:
        frame = image_frame()
        window.last_frame = PreviewFrame(1,frame.pixels,frame.received_ns,'preview',
                                        metadata={'exposure_setting_us':349997.985})
        window.last_frame_ns = time.monotonic_ns()-5_000_000_000
        window.bridge_event((window.source_generation,{'type':'control_state','generation':1,
                                                      'phase':'paused','reason':'set_preview_exposure'}))
        window.operation({'kind':'error','message':'Exposure readback is invalid: actual_us=400002.99','control_error':True})
        window.update_status()
        assert '采集已暂停' in window.exposure_label.text()
        assert 'actual_us=400002.99' in window.exposure_label.text()
        assert 'actual_us=400002.99' in window.capture_label.text()
        assert '无新帧' in window.metrics_label.text()
        assert window.last_fit is None
        assert window.restart_button.isEnabled()
        assert window.control_history[-1]['type']=='command_error'
        window.operation({'kind':'capture_restarted'})
        assert window.last_control_error is None and window.exposure.preview_error is None
        assert not window.exposure.state.stable
        assert 'actual_us=400002.99' not in window.exposure_label.text()
    finally:
        window.close()
        application.processEvents()
