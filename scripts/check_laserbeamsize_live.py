"""Production GUI/SDK CCD test: auto-exposure, localization, paint FPS and latency.

Run alone. Reference pixels are saved only with --save-reference; never uploaded.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import time

import numpy as np
from PySide6.QtWidgets import QApplication

from check_binning_live import stats
from check_exposure_live import Check
from beamic_pro.app import configure_application


class LaserCheck(Check):
    def __init__(self, args, app):
        self.phase = 'exposure'
        self.results, self.samples, self.fits = [], [], []
        self.latest_fit = None
        self.index = -1
        self.collect_start = self.first_ready = None
        self.saved_formats = set()
        self.initial_stable = None
        self.recovery_started = self.recovery_result = None
        self.stage_started = time.perf_counter()
        self.phases = [('lbs_200ms', 0, .2, False), ('lbs_400ms', 0, .4, False),
                       ('lbs_800ms', 0, .8, False), ('lbs_continuous', 0, 0, False)]
        if args.intervals_ms:
            self.phases = [(f'lbs_{value:g}ms',0,value/1000,False) for value in args.intervals_ms]
        if args.include_geometry:
            self.phases.append(('geometry_1s_manual_comparison', 1, 1., False))
        if args.include_full:
            self.phases.append(('lbs_full_200ms', 0, .2, True))
        if not args.intervals_ms:
            self.phases.append(('lbs_default_1s', 0, 1., False))
        super().__init__(args, app)
        self.window.signals.fit_ready.connect(self.fitted)

    def fitted(self, result):
        frame, fit, _, _, elapsed = result[:5]
        if self.window.last_fit is not fit:
            return
        now = time.perf_counter()
        self.latest_fit = fit.to_dict()
        self.latest_fit['shape'] = frame.shape
        if (self.args.save_reference and self.phase == 'benchmark' and self.collect_start is None
                and tuple(frame.shape) not in self.saved_formats):
            name = f'reference-{frame.shape[1]}x{frame.shape[0]}'
            np.savez_compressed(self.args.output/(name+'.npz'), pixels=frame.pixels,
                                fit_json=json.dumps(fit.to_dict(), ensure_ascii=False),
                                metadata_json=json.dumps(frame.metadata, ensure_ascii=False))
            self.saved_formats.add(tuple(frame.shape))
        if self.collect_start is None or now-elapsed < self.collect_start:
            return
        received = frame.metadata.get('transport_received_perf_ns')
        callback = frame.metadata.get('callback_to_host_receive_ms')
        self.fits.append({'frame_id': frame.frame_id, 'finished_s': now,
                          'elapsed_ms': elapsed*1000, 'fit': fit.to_dict(),
                          'callback_to_fit_ms': None if received is None or callback is None else
                          callback+(time.perf_counter_ns()-received)/1e6,
                          'diagnostics': result[5] if len(result)>5 else {}})

    def painted(self, identity):
        super().painted(identity)
        frame, now = self.window.last_frame, time.perf_counter()
        if self.phase != 'benchmark' or frame is None or frame.frame_id != identity:
            return
        expected = (1536,2048) if self.full else (768,1024)
        if self.window.format_switching or tuple(frame.shape) != expected:
            self.first_ready = None
            return
        if self.collect_start is None:
            if not self.window.exposure.state.stable:
                self.first_ready = None
                return
            if self.first_ready is None:
                self.first_ready = now
            if now-self.first_ready < 4:
                return
            self.collect_start = now
            self.receive_start = self.window.source.receive_count
            self.fits.clear()
            self.window.view.render_times_ms.clear()
        if self.samples and self.samples[-1]['frame_id'] == identity:
            return
        received = frame.metadata.get('transport_received_perf_ns')
        host = (time.perf_counter_ns()-received)/1e6 if received else None
        callback = frame.metadata.get('callback_to_host_receive_ms')
        self.samples.append({'frame_id': identity, 'paint_s': now,
                             'receive_to_paint_ms': host,
                             'callback_to_paint_ms': None if host is None or callback is None else host+callback,
                             **{k:frame.metadata.get(k) for k in ('sdk_array_ms','callback_ms','publish_ms',
                                'host_mapping_copy_ms','exposure_setting_us','pixel_maximum','binning')},
                             'exposure_stable':self.window.exposure.state.stable})

    def advance(self):
        self.index += 1
        if self.index >= len(self.phases):
            self.finish()
            return
        self.name, algorithm, interval, self.full = self.phases[self.index]
        self.stage_started = time.perf_counter()
        self.collect_start = self.first_ready = None
        self.samples, self.fits = [], []
        self.window.algorithm_input.setCurrentIndex(algorithm)
        self.window.localization_input.setValue(interval)
        self.window.full_frame_measurement_input.setChecked(self.full)
        print(json.dumps({'stage':self.name,'status':'waiting'},ensure_ascii=False),flush=True)

    def poll(self):
        now = time.perf_counter()
        if self.error:
            self.finish()
            return
        state = self.window.exposure.state
        if self.phase in ('exposure','recovery'):
            if state.stable and not self.window.pending_exposure:
                if self.terminal_since is None:
                    self.terminal_since = now
                if now-self.terminal_since < 3:
                    return
                if self.phase == 'exposure':
                    self.initial_stable = {'time_s':now-self.started,'first_stable_s':self.terminal_since-self.started,'state':asdict(state),
                                           'exposure_us':self.window.exposure.last_exposure,'fit':self.latest_fit}
                    # Reduce exposure by half and let the production controller recover.
                    self.recovery_started = now
                    self.window.exposure.reset_scene('实机测试：曝光减半后重新稳定')
                    requested = max(self.window.exposure.minimum_us,self.window.exposure.last_exposure*.5)
                    reply = self.window.source.command('set_preview_exposure',purpose='preview',exposure_us=requested)
                    self.window.exposure.acknowledge_preview(reply['exposure_setting_us'],reply['exposure_epoch'],reply['control_generation'])
                    self.phase = 'recovery'
                    self.terminal_since = None
                    self.stage_started = now
                    print(json.dumps({'recovery':'half_exposure','reply':reply},ensure_ascii=False),flush=True)
                else:
                    self.recovery_result = {'seconds_including_3s_confirmation':now-self.recovery_started,
                                            'first_stable_seconds':self.terminal_since-self.recovery_started,
                                            'state':asdict(state),'exposure_us':self.window.exposure.last_exposure}
                    self.phase = 'benchmark'
                    self.advance()
                return
            self.terminal_since = None
            if state.phase in ('limited','no_signal') or now-self.stage_started > 100:
                self.error = 'Exposure failed to reach stable state: '+state.reason
                self.finish()
            return
        if now-self.stage_started > self.args.seconds+100:
            self.error = 'Stage timeout: '+self.name+'; '+state.reason
            self.finish()
            return
        if self.collect_start is None or now-self.collect_start < self.args.seconds:
            return
        if len(self.samples)<2:
            self.error = 'Insufficient frames: '+self.name
            self.finish()
            return
        elapsed = now-self.collect_start
        times = [s['paint_s'] for s in self.samples]
        valid = [f for f in self.fits if f['fit']['valid']]
        centers = [f['fit']['center_x'] for f in valid], [f['fit']['center_y'] for f in valid]
        metrics = {k:stats([s[k] for s in self.samples if s[k] is not None]) for k in (
            'receive_to_paint_ms','callback_to_paint_ms','sdk_array_ms','callback_ms','publish_ms',
            'host_mapping_copy_ms','exposure_setting_us','pixel_maximum')}
        result = {'stage':self.name,'seconds':elapsed,'algorithm':self.window.fit_settings.algorithm,
                  'localization_interval_s':self.window.localization_interval_s,
                  'shape':self.window.last_frame.shape,'display_fps':(len(times)-1)/(times[-1]-times[0]),
                  'receive_fps':(self.window.source.receive_count-self.receive_start)/elapsed,
                  'painted_frames':len(self.samples),'fit_count':len(self.fits),'valid_fit_count':len(valid),
                  'exposure_stable_paint_fraction':sum(s['exposure_stable'] for s in self.samples)/len(self.samples),
                  'completed_fit_hz':len(self.fits)/elapsed,
                  'fit_ms':stats([f['elapsed_ms'] for f in self.fits]),
                  'callback_to_fit_ms':stats([f['callback_to_fit_ms'] for f in self.fits if f['callback_to_fit_ms'] is not None]),
                  'phase_ms':{k:stats([f['diagnostics'][k] for f in self.fits if k in f['diagnostics']])
                              for k in ('coarse_ms','local_prepare_ms','refine_ms','raw_audit_ms','global_guard_ms','total_ms')},
                  'render_ms':stats(list(self.window.view.render_times_ms)),
                  'render_shape':self.window.view.render_shape,
                  'viewport_size':[self.window.view.viewport().width(),self.window.view.viewport().height()],
                  'exposure_check_ms':stats(list(getattr(self.window,'exposure_times_ms',[]))),
                  'center_std_px':None if not valid else [float(np.std(v)) for v in centers],
                  'last_fit':self.latest_fit,'formal_measurement_ready':self.window.capture_ready,**metrics}
        self.results.append(result)
        (self.args.output/f'{self.name}.json').write_text(json.dumps({'summary':result,'paint_samples':self.samples,
                                                                   'fit_samples':self.fits},ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(result,ensure_ascii=False),flush=True)
        self.advance()

    def finish(self):
        if self.finished:
            return
        self.finished = True
        self.timer.stop()
        source = self.window.source
        final_state = asdict(self.window.exposure.state)
        self.window.close()
        report = {'date':'2026-12-12','status':'failed' if self.error else 'complete','error':self.error,
                  'source':source.capabilities.get('source') if source else None,
                  'package':'laserbeamsize==2.5.0','requested_fps':20,'seconds':time.perf_counter()-self.started,
                  'scene':'Actual connected CCD facing Gaussian beam; external beam position not changed by software',
                  'initial_stable':self.initial_stable,'half_exposure_recovery':self.recovery_result,
                  'final_state':final_state,'exposure_writes':self.writes,'stages':self.results,
                  'exposure_frames':self.frames,'reference_formats_saved':[list(v) for v in self.saved_formats],
                  'settings_restore':getattr(source,'settings_restore_report',None),
                  'format_restore':getattr(source,'format_restore_report',None),
                  'latency_clock_uncertainty_ms':getattr(source,'clock_uncertainty_ms',None),
                  'bridge_sha256':hashlib.sha256(self.args.bridge.read_bytes()).hexdigest(),
                  'profile_sha256':hashlib.sha256(self.args.profile.read_bytes()).hexdigest(),
                  'source_hashes':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in (
                      Path('src/beamic_pro/app.py'),Path('src/beamic_pro/view.py'),
                      Path('src/beamic_pro/exposure.py'),Path('src/beamic_pro/beam_locator.py'),
                      Path('src/beamic_pro/laserbeamsize_engine.py'))},
                  'scope':'Numeric preview snapshot/paint FPS, not verified hardware exposure FPS. Latencies start at SDK callback; exclude exposure, pre-callback USB and display scanout. Nominal ADC ceiling is not calibrated saturation. Formal metrology remains gated.'}
        (self.args.output/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({k:report[k] for k in ('status','error','source','settings_restore')},ensure_ascii=False),flush=True)
        self.app.quit()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('bridge','profile','output','data-dir'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--seconds',type=float,default=20)
    parser.add_argument('--include-geometry',action='store_true')
    parser.add_argument('--include-full',action='store_true')
    parser.add_argument('--save-reference',action='store_true')
    parser.add_argument('--intervals-ms',type=float,nargs='+')
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=False)
    app=QApplication([])
    configure_application(app)
    check=LaserCheck(args,app)
    app.exec()
    return int(bool(check.error))


if __name__=='__main__':
    raise SystemExit(main())
