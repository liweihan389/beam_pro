"""Bounded production-Window/CCD integration check (public SDK, Qt input events)."""
import argparse
import json
import math
import os
from pathlib import Path
import time

os.environ.pop("QT_QPA_PLATFORM", None)
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
import numpy as np
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from beamic_pro.app import Window, configure_application

parser = argparse.ArgumentParser()
parser.add_argument("--profile", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
parser.add_argument("--bench-seconds", type=float, default=15.)
args = parser.parse_args()
args.output.mkdir(parents=True, exist_ok=True)
state = args.output / "app-state"
state.mkdir(exist_ok=True)
(state / "camera-settings.json").write_text('{"measurement_full_frame": false}', encoding="utf-8")
app = QApplication([])
configure_application(app)
window = Window(state, localization_interval=.2)
window.show()
report = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "tests": [], "stages": [],
          "note": "Software preview rates; latency begins at SDK callback, excludes sensor/USB before callback and monitor scanout. Preview stability does not certify frame exposure or saturation."}
paints, fits, link_observations = [], [], []
def painted(identity):
    paints.append((time.perf_counter(), identity))
def fitted(result):
    if window.last_fit is result[1]:
        fits.append((time.perf_counter(), result[1].valid, result[4]*1000))
        link_observations.append(sum(item.data(0)=="center_link" for item in window.view.items))
window.view.frame_painted.connect(painted)
window.signals.fit_ready.connect(fitted)

def pump(seconds):
    deadline = time.perf_counter()+seconds
    while time.perf_counter()<deadline:
        app.processEvents()
        time.sleep(.002)

def until(condition, timeout=10):
    deadline = time.perf_counter()+timeout
    while time.perf_counter()<deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(.002)
    raise AssertionError("Timeout: "+window.exposure.state.reason+" / "+window.fit_label.text())

def check(name, condition, **details):
    report["tests"].append({"name":name,"passed":bool(condition),**details})
    print(json.dumps(report["tests"][-1],ensure_ascii=False),flush=True)
    assert condition, name

def stats(values):
    return {"count":len(values),"p50":float(np.percentile(values,50)),"p95":float(np.percentile(values,95))} if len(values) else None

def bench(name):
    window.latencies.clear()
    window.callback_display_latencies.clear()
    window.exposure_times_ms.clear()
    start=time.perf_counter()
    pump(max(1.,args.bench_seconds))
    selected=[v for v in paints if v[0]>=start]
    selected_fits=[v for v in fits if v[0]>=start]
    value={"name":name,"duration_s":time.perf_counter()-start,"painted":len(selected),
           "display_fps":(len(selected)-1)/(selected[-1][0]-selected[0][0]) if len(selected)>1 else 0,
           "received_fps":window.received_rate.fps,"fit_count":len(selected_fits),
           "valid_fit_count":sum(v[1] for v in selected_fits),"fit_ms":stats([v[2] for v in selected_fits]),
           "host_receive_to_paint_ms":stats(window.latencies),"callback_to_paint_ms":stats(window.callback_display_latencies),
           "exposure_inspect_ms":stats(window.exposure_times_ms),"exposure_us":window.current_exposure_us(),
           "auto_exposure":window.exposure.enabled,"exposure_stable":window.exposure.state.stable,
           "editable_circle":window.view.fixed_editable}
    report["stages"].append(value)
    print(json.dumps(value,ensure_ascii=False),flush=True)

def key(direction):
    until(window.manual_exposure_available)
    count=len(window.manual_exposure_history)
    before=window.current_exposure_us()
    started=time.perf_counter()
    window.view.setFocus()
    QTest.keyClick(window.view.viewport(),Qt.Key.Key_Up if direction>0 else Qt.Key.Key_Down)
    until(lambda:len(window.manual_exposure_history)>count and window.manual_exposure_available())
    value=window.manual_exposure_history[-1]
    check("manual_key_"+("up" if direction>0 else "down"),direction*(value["actual_us"]-before)>.1,
          before_us=before,actual_us=value["actual_us"],attempts=value["attempts"],
          ack_and_transition_ms=(time.perf_counter()-started)*1000,display=window.exposure_value_label.text())

def prepare_exposure(exposure):
    # Test setup only; production manual inputs above use the real key event path.
    window.pending_exposure=True
    def set_value():
        try:
            value=window.source.command("set_preview_exposure",purpose="preview",exposure_us=exposure)
            window.signals.operation.emit({"kind":"preview_exposure","value":value,"generation":window.source_generation})
        except Exception as error:
            window.signals.operation.emit({"kind":"manual_exposure_error","message":str(error)})
    window.pool.submit(set_value)
    until(window.manual_exposure_available)

def drag(start,end):
    QTest.mousePress(window.view.viewport(),Qt.MouseButton.LeftButton,pos=window.view.mapFromScene(QPointF(*start)))
    QTest.mouseMove(window.view.viewport(),window.view.mapFromScene(QPointF(*end)))
    QTest.mouseRelease(window.view.viewport(),Qt.MouseButton.LeftButton,pos=window.view.mapFromScene(QPointF(*end)))
    app.processEvents()

def wheel(delta):
    view=window.view
    p=view.viewport().rect().center()
    event=QWheelEvent(QPointF(p),QPointF(view.viewport().mapToGlobal(p)),QPoint(),QPoint(0,delta),
                      Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
    app.sendEvent(view.viewport(),event)

source=None
try:
    window.connect_bridge(Path("bridge/bin/Release/net48/BeamMicBridge.exe").resolve(),args.profile.resolve(),
                          preview_exposure_us=0,auto_preview_exposure=True)
    until(lambda:window.last_fit and window.last_fit.valid and window.exposure.state.stable,45)
    source=window.source
    report.update(source=window.capabilities.get("source"),shape=window.last_frame.shape,algorithm=window.fit_settings.algorithm,
                  minimum_us=window.exposure.minimum_us,maximum_us=window.exposure.maximum_us,
                  sdk_ui_increment_us=window.exposure.step_us,localization_interval_s=window.localization_interval_s)
    check("auto_exposure_and_localization",window.exposure.state.stable and window.last_fit.valid,
          exposure_us=window.current_exposure_us(),peak_fraction=window.exposure.state.peak_fraction)
    bench("auto_baseline")
    window.auto_exposure_input.setChecked(False)
    key(-1)
    key(1)
    prepare_exposure(0)
    key(1)
    check("hardware_noop_advance",len(window.manual_exposure_history[-1]["attempts"])>=2)
    key(-1)
    prepare_exposure(1200)
    check("milliseconds_display","ms" in window.exposure_value_label.text(),text=window.exposure_value_label.text())
    key(1)
    key(-1)
    held=window.current_exposure_us()
    pump(.6)
    check("manual_holds_even_when_saturated",abs(window.current_exposure_us()-held)<.1 and not window.exposure.enabled,
          exposure_us=held,reason=window.exposure.state.reason)
    window.auto_exposure_input.setChecked(True)
    until(lambda:window.exposure.state.stable and window.last_fit and window.last_fit.valid,20)
    check("auto_resumes",window.exposure.state.stable,exposure_us=window.current_exposure_us())
    window.fixed_circle_button.click()
    original=window.view.fixed_fit
    assert original is not None
    window.movable_circle_input.setChecked(True)
    x,y=original.boundary_center
    drag((x,y),(x+15,y-10))
    moved=window.view.fixed_fit
    check("circle_drag",np.linalg.norm(moved.boundary_center-[x+15,y-10])<3,
          before=original.boundary_center.tolist(),after=moved.boundary_center.tolist())
    transform=window.view.transform().m11()
    wheel(240)
    resized=window.view.fixed_fit
    check("circle_wheel",abs(resized.radius_minor/moved.radius_minor-1.21)<1e-6 and window.view.transform().m11()==transform,
          before_minor=moved.radius_minor,after_minor=resized.radius_minor)
    x,y=resized.boundary_center
    dx,dy=resized.radius_major*math.cos(resized.angle_rad),resized.radius_major*math.sin(resized.angle_rad)
    drag((x+dx,y+dy),(x+dx*1.15,y+dy*1.15))
    check("circle_edge_resize",abs(window.view.fixed_fit.radius_major/resized.radius_major-1.15)<.03)
    check("fit_is_separate",original.radius_minor==moved.radius_minor and window.last_fit is not resized)
    window.connect_centers_input.setChecked(True)
    window.track_center_input.setChecked(True)
    link_observations.clear()
    bench("auto_with_editable_reference")
    report["center_link_observations"]={"fits":len(link_observations),"visible":sum(v>0 for v in link_observations)}
    check("center_tracking_and_link",any(v>0 for v in link_observations),**report["center_link_observations"])
    latest=window.view.current_fit
    check("tracking_marker",any(item.data(0)=="live_center" for item in window.view.items))
    window.track_center_input.setChecked(False)
    check("link_independent_of_tracking",not any(item.data(0)=="live_center" for item in window.view.items)
          and any(item.data(0)=="center_link" for item in window.view.items))
    window.track_center_input.setChecked(True)
    window.connect_centers_input.setChecked(False)
    check("tracking_independent_of_link",any(item.data(0)=="live_center" for item in window.view.items)
          and not any(item.data(0)=="center_link" for item in window.view.items))
    window.connect_centers_input.setChecked(True)
    window.view.set_fit_freshness(False,2.1)
    check("expired_tracking_hidden",not any(item.data(0) in ("live_center","center_link") for item in window.view.items))
    until(lambda:window.view.current_fit is not None and window.view.current_fit.frame_id>latest.frame_id
          and any(item.data(0)=="center_link" for item in window.view.items))
    check("tracking_recovers_on_new_fit",window.view.current_fit.frame_id>latest.frame_id)
    window.movable_circle_input.setChecked(False)
    locked=window.view.fixed_fit
    drag(locked.boundary_center,locked.boundary_center+[15,10])
    check("circle_lock",window.view.fixed_fit is locked)
    window.view.set_image(window.last_frame)
    window.grab().save(str(args.output/"main-window.png"))
    window.fixed_circle_button.click()
    check("circle_release",window.view.fixed_fit is None and not window.movable_circle_input.isChecked())
    check("formal_preview_gate_preserved",not window.capture_ready and not window.last_frame.exposure_verified)
    report["latest_frame_metadata"]=window.last_frame.metadata
    report["latest_localization"]=window.localization_diagnostics[-1] if window.localization_diagnostics else None
    report["success"]=True
except Exception as error:
    report["success"]=False
    report["error"]=repr(error)
    print(report["error"],flush=True)
finally:
    window.close()
    app.processEvents()
    if source is not None:
        report["settings_restore"]=source.settings_restore_report
        report["format_restore"]=source.format_restore_report
    (args.output/"result.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
raise SystemExit(0 if report["success"] else 1)
