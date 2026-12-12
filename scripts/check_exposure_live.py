"""Exercise production preview auto-exposure on the actual CCD; no images saved."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import time

os.environ.pop('QT_QPA_PLATFORM', None)
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from beamic_pro.app import Window, configure_application


class Check:
    def __init__(self, args, app):
        self.args, self.app = args, app
        self.started = time.perf_counter()
        self.events, self.frames, self.writes = [], [], []
        self.error, self.finished = None, False
        self.terminal_since = None
        self.window = Window(args.data_dir, localization_interval=1)
        self.window.fps_input.setValue(20)
        self.window.view.frame_painted.connect(self.painted)
        self.window.signals.bridge_event.connect(self.event)
        self.window.signals.operation.connect(self.operation)
        self.window.show()
        self.window.connect_bridge(args.bridge, args.profile, preview_exposure_us=0, auto_preview_exposure=True)
        self.timer = QTimer()
        self.timer.timeout.connect(self.poll)
        self.timer.start(100)

    def event(self, payload):
        event = payload[1]
        if event.get('type') != 'frame':
            self.events.append({'time_s': time.perf_counter()-self.started, **event})
        if event.get('type') == 'error':
            self.error = event.get('message')

    def operation(self, result):
        if result['kind'] == 'preview_exposure':
            self.writes.append({'time_s': time.perf_counter()-self.started, **result['value']})
            print(json.dumps({'exposure': self.writes[-1]}, ensure_ascii=False), flush=True)
        elif result['kind'] in ('error', 'camera_format_error'):
            self.error = result.get('message')

    def painted(self, identity):
        frame = self.window.last_frame
        if frame is None or frame.frame_id != identity:
            return
        self.frames.append({'time_s': time.perf_counter()-self.started, 'frame_id': identity,
                            'shape': frame.shape, 'exposure_epoch': frame.exposure_epoch,
                            'state': asdict(self.window.exposure.state),
                            'capture_ready': self.window.capture_ready,
                            'received_fps': self.window.received_rate.fps, 'display_fps': self.window.display_rate.fps,
                            'metadata': {k: frame.metadata.get(k) for k in (
                                'control_generation', 'source', 'original_bits_per_pixel', 'preview_nominal_ceiling',
                                'preview_ceiling_verified', 'exposure_setting_us', 'pixel_maximum', 'pixel_minimum',
                                'callback_ms', 'sdk_array_ms', 'raster_path')}})

    def poll(self):
        if self.error:
            self.finish()
            return
        state = self.window.exposure.state
        terminal = state.stable or state.phase in ('no_signal', 'limited')
        if terminal and not self.window.pending_exposure:
            if self.terminal_since is None:
                self.terminal_since = time.perf_counter()
            if time.perf_counter()-self.terminal_since >= 5:
                self.finish()
                return
        else:
            self.terminal_since = None
        if time.perf_counter()-self.started > 100:
            self.error = 'No stable or bounded-stop state within 100 seconds'
            self.finish()

    def finish(self):
        if self.finished:
            return
        self.finished = True
        self.timer.stop()
        source = self.window.source
        final = asdict(self.window.exposure.state)
        capabilities = dict(self.window.capabilities)
        pending = self.window.pending_exposure
        self.window.close()
        report = {'status': 'failed' if self.error else 'complete', 'error': self.error,
                  'seconds': time.perf_counter()-self.started, 'images_saved': False,
                  'policy': asdict(self.window.exposure.policy), 'final_state': final,
                  'pending_at_finish': pending, 'writes': self.writes, 'frames': self.frames,
                  'events': self.events, 'capabilities': capabilities,
                  'settings_restore': getattr(source, 'settings_restore_report', None),
                  'format_restore': getattr(source, 'format_restore_report', None),
                  'scope': 'Actual CCD numeric preview; nominal ceiling is not a saturation calibration; no formal metrology enabled.'}
        (self.args.output/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'status': report['status'], 'error': self.error, 'final': final, 'restore': report['settings_restore']}, ensure_ascii=False), flush=True)
        self.app.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('bridge', 'profile', 'output', 'data-dir'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    app = QApplication([])
    configure_application(app)
    check = Check(args, app)
    app.exec()
    return int(bool(check.error))


if __name__ == '__main__':
    raise SystemExit(main())
