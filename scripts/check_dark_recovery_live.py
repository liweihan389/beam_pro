"""Public-SDK/production-UI regression for the maximum-exposure freeze."""
import argparse
import json
import os
from pathlib import Path
import time

os.environ.pop('QT_QPA_PLATFORM',None)
os.environ.setdefault('OPENBLAS_NUM_THREADS','1')
os.environ.setdefault('OMP_NUM_THREADS','1')
from PySide6.QtWidgets import QApplication
from beamic_pro.app import Window,configure_application

parser=argparse.ArgumentParser()
parser.add_argument('--profile',type=Path,required=True)
parser.add_argument('--output',type=Path,required=True)
args=parser.parse_args()
args.output.mkdir(parents=True,exist_ok=True)
state=args.output/'app-state';state.mkdir(exist_ok=True)
(state/'camera-settings.json').write_text('{"measurement_full_frame":false}',encoding='utf-8')
app=QApplication([]);configure_application(app)
window=Window(state,localization_interval=.2);window.show()
report={'started':time.strftime('%Y-%m-%d %H:%M:%S'),'tests':[],
        'note':'Long-exposure and failure recovery on the physical CCD; no metrology verification is implied.'}
paints=[]
window.view.frame_painted.connect(lambda identity:paints.append((time.perf_counter(),identity)))
def pump(seconds):
    end=time.perf_counter()+seconds
    while time.perf_counter()<end:
        app.processEvents();time.sleep(.002)
def until(condition,timeout=15):
    end=time.perf_counter()+timeout
    while time.perf_counter()<end:
        app.processEvents()
        if condition():return
        time.sleep(.002)
    raise AssertionError('Timeout: '+window.exposure_label.text())
def check(name,condition,**details):
    value={'name':name,'passed':bool(condition),**details}
    report['tests'].append(value);print(json.dumps(value,ensure_ascii=False),flush=True)
    assert condition,name
def set_exposure(value):
    replies=[];window.pending_exposure=True
    def command():
        try:
            reply=window.source.command('set_preview_exposure',purpose='preview',exposure_us=value)
            replies.append(reply)
            window.signals.operation.emit({'kind':'preview_exposure','value':reply,'generation':window.source_generation})
        except Exception as error:
            window.signals.operation.emit({'kind':'error','message':str(error),'control_error':True})
    window.pool.submit(command)
    until(lambda:not window.pending_exposure and window.exposure.pending_us is None)
    assert replies,window.exposure_label.text()
    return replies[0]
def fps(seconds):
    start=time.perf_counter();pump(seconds)
    samples=[v for v in paints if v[0]>=start]
    return (len(samples)-1)/(samples[-1][0]-samples[0][0]) if len(samples)>1 else 0
source=None
try:
    window.connect_bridge(Path('bridge/bin/Release/net48/BeamMicBridge.exe').resolve(),args.profile.resolve(),
                          preview_exposure_us=0,auto_preview_exposure=False)
    until(lambda:window.last_frame is not None and window.manual_exposure_available(),45)
    source=window.source
    high=window.exposure.maximum_us
    value=set_exposure(high)
    report['source']=window.capabilities.get('source');report['maximum_reply']=value
    check('upper_readback_inside_reported_range',window.exposure.minimum_us<=value['exposure_setting_us']<=high and value['boundary_retry_count']<=2,**value)
    before=window.last_frame.frame_id
    long_fps=fps(6)
    check('maximum_exposure_continues_frames',window.last_frame.frame_id>before and long_fps>1,
          display_fps=long_fps,frame_advance=window.last_frame.frame_id-before,phase=window.camera_phase)
    # With the physical beam absent, the real controller must hold its learned
    # ceiling, rather than repeatedly writing the nominal maximum forever.
    window.auto_exposure_input.setChecked(True)
    pump(3)
    report['auto_at_upper']={'phase':window.exposure.state.phase,'reason':window.exposure.state.reason,
                            'current_us':window.current_exposure_us(),'usable_ceiling_us':window.exposure.preview_maximum_us,
                            'control_generation':window.last_control_generation}
    check('auto_controller_still_receives_frames',window.last_frame.frame_id>before)
    if window.exposure.state.phase=='no_signal':
        generation=window.last_control_generation
        pump(2)
        check('dark_ceiling_does_not_repeat_writes',window.last_control_generation==generation and window.exposure.state.phase=='no_signal')
        report['physical_no_signal_checked']=True
    else:
        report['physical_no_signal_checked']=False
    window.auto_exposure_input.setChecked(False)
    until(window.manual_exposure_available)
    # Deliberately invalid before any hardware Set: reproduce the existing
    # fail-closed pause, then exercise the user's real recovery button.
    error_seen=[]
    def bad_request():
        try:
            window.source.command('set_preview_exposure',purpose='preview',exposure_us=1)
        except Exception as error:
            error_seen.append(str(error))
            window.signals.operation.emit({'kind':'error','message':str(error),'control_error':True})
    window.pool.submit(bad_request)
    until(lambda:bool(error_seen) and window.last_control_error is not None)
    pump(2.2)
    check('paused_error_visible_without_new_frame',window.camera_phase=='paused' and '控制失败' in window.exposure_label.text(),
          exposure_status=window.exposure_label.text(),capture_status=window.capture_label.text())
    before=window.last_frame.frame_id
    start=time.perf_counter()
    window.restart_button.click()
    until(lambda:not window.restarting and window.last_control_error is None and window.last_frame.frame_id>before,20)
    check('recovery_button_resumes_frames',window.camera_phase=='accepting' and window.exposure.preview_error is None,
          recovered_ms=(time.perf_counter()-start)*1000,new_frame_id=window.last_frame.frame_id)
    short=set_exposure(1000)
    short_fps=fps(6)
    check('return_to_short_exposure',short_fps>long_fps and window.camera_phase=='accepting',
          actual_us=short['exposure_setting_us'],display_fps=short_fps)
    check('preview_measurement_gate_unchanged',not window.capture_ready and not window.last_frame.exposure_verified)
    window.grab().save(str(args.output/'recovered-window.png'))
    report['recent_control_events']=list(window.control_history)
    report['success']=True
except Exception as error:
    report['success']=False;report['error']=repr(error);print(report['error'],flush=True)
finally:
    window.close();app.processEvents()
    if source:
        report['settings_restore']=source.settings_restore_report
        report['format_restore']=source.format_restore_report
    (args.output/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
raise SystemExit(0 if report['success'] else 1)
