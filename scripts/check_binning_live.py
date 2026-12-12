"""Visible production-Window hardware check; saves timings/metadata, never pixels.

Run with no other camera client using the requested device. The device profile
must contain vendor-created, verified full-field 2x2 and full-frame presets.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time

os.environ.pop("QT_QPA_PLATFORM", None)
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from beamic_pro.app import Window, configure_application


def stats(values):
    if not values:
        return None
    return {"count": len(values), "p50": float(np.percentile(values, 50)),
            "p95": float(np.percentile(values, 95)), "maximum": float(max(values))}


class LiveCheck:
    def __init__(self, args, app):
        self.args, self.app = args, app
        self.started = time.perf_counter()
        self.events, self.results, self.samples = [], [], []
        self.stage_index = -1
        self.failed = None
        self.finished = False
        self.window = Window(args.data_dir, localization_interval=1)
        self.window.fps_input.setValue(args.fps)
        self.window.view.frame_painted.connect(self.painted)
        self.window.signals.bridge_event.connect(self.event)
        self.window.signals.operation.connect(self.operation)
        self.window.show()
        self.phases = [
            ("binning_default_measurement", False, 0, (768, 1024), 8, args.seconds),
            ("full_measurement_opt_in", True, 0, (1536, 2048), 5, args.seconds),
            ("finding_uses_binning", True, 1, (768, 1024), 3, 8),
            ("binning_measurement_restored", False, 0, (768, 1024), 5, args.seconds),
        ]
        self.initial_checkbox = self.window.full_frame_measurement_input.isChecked()
        if self.initial_checkbox:
            raise RuntimeError("Use a new data directory to verify the factory default")
        self.advance()
        self.window.connect_bridge(args.bridge, args.profile, preview_exposure_us=0)
        self.timer = QTimer()
        self.timer.timeout.connect(self.poll)
        self.timer.start(100)

    def event(self, payload):
        _, event = payload
        if event.get('type') != 'frame':
            self.events.append({"time_s": time.perf_counter() - self.started, **event})
            if event.get('type') in ('error', 'log'):
                print(json.dumps({'event': event}, ensure_ascii=False), flush=True)

    def operation(self, result):
        if result.get('kind') in ('error', 'camera_format_error'):
            self.failed = result.get('message', 'Camera control failed')
            print(json.dumps({'error': self.failed}, ensure_ascii=False), flush=True)
            QTimer.singleShot(0, self.finish)

    def advance(self):
        self.stage_index += 1
        if self.stage_index >= len(self.phases):
            self.finish()
            return
        self.name, full, mode, self.shape, self.warmup, self.duration = self.phases[self.stage_index]
        self.stage_began = time.perf_counter()
        self.first_paint = None
        self.samples = []
        self.seen = set()
        self.collect_began = None
        self.receive_start = None
        self.window.full_frame_measurement_input.setChecked(full)
        self.window.mode.setCurrentIndex(mode)
        self.window.fit_times_ms.clear()
        print(json.dumps({"stage": self.name, "state": "waiting", "time_s": self.stage_began - self.started}), flush=True)

    def painted(self, identity):
        frame = self.window.last_frame
        now = time.perf_counter()
        if frame is None or frame.frame_id != identity or tuple(frame.shape) != self.shape or self.window.format_switching:
            return
        expected = 'full' if self.shape[1] == 2048 else 'binning'
        if frame.metadata.get('acquisition_format') != expected:
            return
        if self.first_paint is None:
            self.first_paint = now
        if now - self.first_paint < self.warmup or identity in self.seen:
            return
        if self.collect_began is None:
            self.collect_began = now
            self.receive_start = self.window.source.receive_count
            self.window.fit_times_ms.clear()
        self.seen.add(identity)
        host_ms = (time.monotonic_ns() - frame.received_ns) / 1e6
        received_perf = frame.metadata.get('transport_received_perf_ns')
        if received_perf is not None:
            host_ms = (time.perf_counter_ns() - received_perf) / 1e6
        callback_host_ms = frame.metadata.get('callback_to_host_receive_ms')
        self.samples.append({"paint_s": now, "frame_id": identity, "receive_to_paint_ms": host_ms,
                             "callback_to_paint_estimate_ms": None if callback_host_ms is None else callback_host_ms + host_ms,
                             **{key: frame.metadata.get(key) for key in (
                                 'callback_ms', 'sdk_array_ms', 'raw_get_copy_ms', 'publish_ms', 'range_ms',
                                 'shared_memory_write_ms', 'host_mapping_copy_ms', 'raster_path',
                                 'lossless_full_frame_comparisons', 'lossless_fallback_reason', 'binning')}})

    def poll(self):
        now = time.perf_counter()
        if self.first_paint is None:
            if now - self.stage_began > 90:
                self.failed = f"No matching paint for {self.name} within 90 seconds"
                self.finish()
            return
        if self.collect_began is None or now - self.collect_began < self.duration:
            return
        if len(self.samples) < 2:
            self.failed = f"Insufficient painted frames for {self.name}"
            self.finish()
            return
        frame = self.window.last_frame
        interval = self.samples[-1]['paint_s'] - self.samples[0]['paint_s']
        elapsed = now - self.collect_began
        metrics = {key: stats([s[key] for s in self.samples if s.get(key) is not None]) for key in (
            'receive_to_paint_ms', 'callback_to_paint_estimate_ms', 'callback_ms', 'sdk_array_ms',
            'publish_ms', 'host_mapping_copy_ms')}
        result = {"stage": self.name, "shape": list(frame.shape), "dtype": frame.pixels.dtype.str,
                  "seconds": elapsed, "painted_frames": len(self.samples),
                  "display_fps": (len(self.samples) - 1) / interval,
                  "descriptor_receive_fps": (self.window.source.receive_count - self.receive_start) / elapsed,
                  "first_matching_paint_after_request_ms": (self.first_paint - self.stage_began) * 1000,
                  "measurement_full_frame": self.window.camera_settings.measurement_full_frame,
                  "mode": self.window.mode.currentText(), "applied_format": self.window.applied_camera_format,
                  "raster_paths": dict(Counter(s['raster_path'] for s in self.samples)),
                  "fit_ms": stats(list(self.window.fit_times_ms)),
                  "actual_localization_hz": self.window.processed_rate.fps,
                  "paint_interval_ms": stats(list(np.diff([s['paint_s'] for s in self.samples]) * 1000)),
                  "latest_frame_metadata": frame.metadata, "quantitative_ready": self.window.capture_ready,
                  **metrics}
        self.results.append(result)
        (self.args.output / f"samples-{self.name}.json").write_text(json.dumps(self.samples, indent=2), encoding='utf-8')
        print(json.dumps(result, ensure_ascii=False), flush=True)
        self.advance()

    def finish(self):
        if self.finished:
            return
        self.finished = True
        if hasattr(self, 'timer'):
            self.timer.stop()
        source = self.window.source
        final_settings = json.loads(self.window.camera_settings_path.read_text(encoding='utf-8')) if self.window.camera_settings_path.exists() else {}
        self.window.close()
        report = {"started_utc": datetime.now(timezone.utc).isoformat(), "status": 'failed' if self.failed else 'complete',
                  "error": self.failed, "requested_fps": self.args.fps, "localization_interval_s": 1,
                  "initial_full_frame_checkbox": self.initial_checkbox,
                  "final_camera_settings": final_settings, "images_saved": False,
                  "source": None if source is None else source.capabilities.get('source'),
                  "restore": getattr(source, 'format_restore_report', None),
                  "settings_restore": getattr(source, 'settings_restore_report', None),
                  "latency_clock_uncertainty_ms": getattr(source, 'clock_uncertainty_ms', None),
                  "profile_sha256": hashlib.sha256(self.args.profile.read_bytes()).hexdigest(),
                  "bridge_sha256": hashlib.sha256(self.args.bridge.read_bytes()).hexdigest(),
                  "latency_scope": 'startup-synchronized vendor callback entry to Qt paint event; exposure, USB before callback and physical display scanout are excluded',
                  "scene": 'CCD connected; not placed in front of beam; throughput test only',
                  "stages": self.results, "events": self.events}
        (self.args.output / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'status': report['status'], 'restore': report['restore'], 'output': str(self.args.output)}, ensure_ascii=False), flush=True)
        self.app.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge', type=Path, required=True)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--seconds', type=float, default=30)
    parser.add_argument('--fps', type=float, default=20)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    app = QApplication([])
    configure_application(app)
    check = LiveCheck(args, app)
    app.exec()
    return 1 if check.failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
