"""Production Window A/B localization timing on CCD; no synthetic beam substitution.

Run alone, with no other client owning this camera. Saves metadata only.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import time

from PySide6.QtWidgets import QApplication

from check_binning_live import LiveCheck, stats
from beamic_pro.app import configure_application


class LocalizationCheck(LiveCheck):
    def __init__(self, args, app):
        self.fit_samples = []
        self.collect_began_monotonic = None
        super().__init__(args, app)
        self.window.signals.fit_ready.connect(self.fitted)

    def fitted(self, result):
        if self.collect_began is None or self.finished:
            return
        frame, fit, generation, selection_generation, elapsed = result[:5]
        now = time.perf_counter()
        if self.window.last_fit is not fit or now - elapsed < self.collect_began:
            return
        self.fit_samples.append({'frame_id': frame.frame_id, 'finished_s': now,
                                 'started_s_estimate': now-elapsed, 'elapsed_ms': elapsed*1000,
                                 'valid': fit.valid,
                                 'diagnostics': result[5] if len(result) > 5 else None})

    def advance(self):
        if self.stage_index < 0:
            # Same device, format, controls, display request and 1 Hz schedule.
            self.phases = [
                ('legacy_binning_1hz', False, 0, (768, 1024), 6, self.args.seconds),
                ('adaptive_binning_1hz', False, 0, (768, 1024), 4, self.args.seconds),
                ('adaptive_binning_continuous', False, 0, (768, 1024), 4, self.args.seconds),
            ]
            if self.args.intervals_ms:
                self.phases = [(f'adaptive_binning_{value:g}ms', False, 0, (768, 1024),
                                6 if index == 0 else 4, self.args.seconds)
                               for index, value in enumerate(self.args.intervals_ms)]
        if self.stage_index >= 0 and self.results:
            diagnostics = list(self.window.localization_diagnostics)
            self.results[-1]['localization_diagnostics'] = diagnostics
            self.results[-1]['phase_ms'] = {key: stats([d[key] for d in diagnostics]) for key in (
                'coarse_ms', 'local_prepare_ms', 'bin_ms', 'refine_ms', 'raw_audit_ms', 'global_guard_ms', 'total_ms')}
            self.results[-1]['render_ms'] = stats(list(self.window.view.render_times_ms))
            self.results[-1]['scene_note'] = 'Actual CCD raster; no beam guaranteed. Invalid fits do not establish optical precision.'
            self.results[-1]['localization_interval_s'] = self.window.localization_interval_s
            self.results[-1]['fit_samples'] = list(self.fit_samples)
            starts = [v for v in self.window.analysis_starts if self.collect_began_monotonic is not None and v >= self.collect_began_monotonic]
            self.results[-1]['actual_start_interval_ms'] = stats([(b-a)*1000 for a, b in zip(starts, starts[1:])])
            self.results[-1]['completed_fit_attempts'] = len(self.fit_samples)
            self.results[-1]['completed_fit_attempts_hz'] = len(self.fit_samples) / self.results[-1]['seconds']
            self.results[-1]['valid_fit_count'] = sum(v['valid'] for v in self.fit_samples)
        next_index = self.stage_index + 1
        if next_index < len(self.phases):
            adaptive = bool(self.args.intervals_ms) or next_index != 0
            self.window.adaptive_input.setChecked(adaptive)
            interval = self.args.intervals_ms[next_index]/1000 if self.args.intervals_ms else (0 if next_index == 2 else 1)
            self.window.localization_input.setValue(interval)
            self.window.localization_diagnostics.clear()
            self.window.view.render_times_ms.clear()
            self.fit_samples.clear()
            self.collect_began_monotonic = None
        super().advance()

    def painted(self, identity):
        first = self.collect_began is None
        super().painted(identity)
        if first and self.collect_began is not None:
            self.collect_began_monotonic = time.monotonic()
            self.window.localization_diagnostics.clear()
            self.window.view.render_times_ms.clear()
            self.fit_samples.clear()

    def finish(self):
        import json
        super().finish()
        path = self.args.output / 'result.json'
        if path.exists():
            report = json.loads(path.read_text(encoding='utf-8'))
            report['localization_interval_s'] = None
            report['schedule_note'] = ('Adaptive start-to-start intervals in milliseconds: '+str(self.args.intervals_ms)
                                       if self.args.intervals_ms else 'Per-stage schedule: legacy 1 Hz, adaptive 1 Hz, adaptive continuous.')
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge', type=Path, required=True)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--seconds', type=float, default=30)
    parser.add_argument('--fps', type=float, default=20)
    parser.add_argument('--intervals-ms', type=float, nargs='+', help='Adaptive localization start-to-start intervals, e.g. 200 400 800')
    args = parser.parse_args()
    if args.intervals_ms and any(not 0 < value <= 10000 for value in args.intervals_ms):
        parser.error('intervals must be in (0, 10000] milliseconds')
    args.output.mkdir(parents=True, exist_ok=False)
    app = QApplication([])
    configure_application(app)
    check = LocalizationCheck(args, app)
    app.exec()
    return 1 if check.failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
