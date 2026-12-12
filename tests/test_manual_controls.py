import math
import time
import threading
from dataclasses import replace

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest

from beamic_pro.app import Window
from beamic_pro.manual_exposure import adjust_manual_exposure, format_exposure
from beamic_pro.view import BeamView
from conftest import image_frame


def wait(application, condition, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if condition():
            return
        time.sleep(.005)
    raise AssertionError("Timed out waiting for control state")


@pytest.mark.parametrize("value, expected", [(None,"—"),(11,"11 μs"),(999,"999 μs"),
    (1000,"1 ms"),(10500,"10.5 ms"),(400000,"400 ms")])
def test_exposure_display_units(value, expected):
    assert format_exposure(value) == expected


def test_manual_ten_percent_falls_forward_to_next_readable_setting():
    def setter(request):
        return {"exposure_setting_us": 11. if request < 20 else 20., "exposure_epoch": 2}
    report = adjust_manual_exposure(11, 1, 1, 400000, setter)
    assert report["attempts"] == [{"requested_us":12.,"actual_us":11.}, {"requested_us":20.,"actual_us":20.}]
    assert report["changed"] and report["actual_us"] == 20
    down = adjust_manual_exposure(21, -1, 1, 400000,
        lambda request: {"exposure_us":21. if request > 10 else 10., "epoch":2})
    assert [a["requested_us"] for a in down["attempts"]] == [19.,10.]
    assert down["actual_us"] == 10


def test_manual_bounds_noop_and_retry_limit():
    calls = []
    def setter(request):
        calls.append(request)
        return {"exposure_us":14.}
    assert not adjust_manual_exposure(14,-1,14,400000,setter)["changed"]
    assert calls == []
    report = adjust_manual_exposure(14,1,14,100,setter)
    assert not report["changed"] and calls[-1] == 100
    calls.clear()
    report = adjust_manual_exposure(14,1,14,400000,setter)
    assert len(calls) == 16 and not report["changed"]
    assert adjust_manual_exposure(14,1,14,400000,setter,canceled=lambda:True)["value"] is None


def wheel(application, view, delta=120, modifiers=Qt.KeyboardModifier.NoModifier):
    point = view.viewport().rect().center()
    event = QWheelEvent(QPointF(point), QPointF(view.viewport().mapToGlobal(point)), QPoint(), QPoint(0,delta),
                        Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False)
    application.sendEvent(view.viewport(), event)


def drag(application, view, start, end):
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(QPointF(*start)))
    QTest.mouseMove(view.viewport(), view.mapFromScene(QPointF(*end)))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(QPointF(*end)))
    application.processEvents()


def test_reference_drag_resize_link_and_lock_do_not_modify_fit(application, good_fit):
    view = BeamView()
    view.resize(700,520)
    view.show()
    try:
        view.set_image(image_frame())
        view.overlays(good_fit, [{"kind":"target","x":25,"y":30,"radius":3}])
        view.toggle_fixed_circle()
        view.set_fixed_display(True, True)
        view.set_fixed_editable(True)
        application.processEvents()
        drag(application,view,(150,120),(170,135))
        assert np.linalg.norm(view.fixed_fit.boundary_center-[170,135]) < 1
        assert view.current_fit is good_fit and good_fit.center_x == 150
        moved = view.fixed_fit
        assert np.linalg.norm(moved.center-moved.boundary_center) < 1e-12
        link = next(item for item in view.items if item.data(0)=="center_link")
        assert link.line().x1() == moved.boundary_center[0] and link.line().x2() == 150
        assert any(item.data(0)=="reference_resize_handle" for item in view.items)
        transform = view.transform().m11()
        wheel(application, view)
        assert view.fixed_fit.radius_major == pytest.approx(moved.radius_major*1.1)
        assert view.fixed_fit.radius_minor == pytest.approx(moved.radius_minor*1.1)
        assert view.transform().m11() == transform
        resized = view.fixed_fit
        x,y = resized.boundary_center
        dx,dy = resized.radius_major*math.cos(resized.angle_rad),resized.radius_major*math.sin(resized.angle_rad)
        drag(application,view,(x+dx,y+dy),(x+1.3*dx,y+1.3*dy))
        assert view.fixed_fit.radius_major == pytest.approx(resized.radius_major*1.3,rel=.03)
        assert view.fixed_fit.angle_rad == good_fit.angle_rad
        assert any(item.data(0)=="live_center" for item in view.items)
        view.set_fit_freshness(False,.25)
        assert any(item.data(0)=="center_link" for item in view.items)
        assert any(item.data(0)=="recent_center_age" for item in view.items)
        view.set_fit_freshness(False,.25,failed=True)
        assert not any(item.data(0)=="center_link" for item in view.items)
        assert not any(item.data(0)=="live_center" for item in view.items)
        view.set_fit_freshness(True,0)
        view.set_fixed_editable(False)
        locked = view.fixed_fit
        drag(application,view,locked.boundary_center,locked.boundary_center+[10,10])
        wheel(application,view)
        assert view.fixed_fit is locked and view.transform().m11() != transform
        view.set_fixed_editable(True)
        view.enable_selection(True)
        assert not view.fixed_editable
        view.clear_fixed_circle()
        assert view.fixed_fit is None and not view.fixed_editable and not view.fixed_edited
    finally:
        view.close()


def test_keyboard_manual_exposure_and_input_focus(application,tmp_path):
    window = Window(tmp_path,demo=True)
    window.show()
    try:
        wait(application,lambda: window.last_frame is not None and window.exposure.state.stable)
        assert not window.exposure_up_button.isEnabled()
        value = window.source.exposure_us
        window.auto_exposure_input.setChecked(False)
        window.view.setFocus()
        QTest.keyClick(window.view.viewport(),Qt.Key.Key_Up)
        wait(application,lambda: len(window.manual_exposure_history)==1 and window.manual_exposure_available())
        assert window.source.exposure_us == round(value*1.1)
        assert window.exposure_value_label.text() == format_exposure(window.source.exposure_us)
        assert not window.exposure.enabled
        window.exposure_down_button.click()
        wait(application,lambda: len(window.manual_exposure_history)==2 and window.manual_exposure_available())
        assert window.source.exposure_us == round(round(value*1.1)*.9)
        window.fps_input.setFocus()
        before = window.fps_input.value()
        QTest.keyClick(window.fps_input,Qt.Key.Key_Up)
        assert window.fps_input.value() > before
        assert len(window.manual_exposure_history)==2
        wait(application,lambda: window.last_fit and window.last_fit.valid)
        window.fixed_circle_button.click()
        window.movable_circle_input.setChecked(True)
        assert window.view.fixed_editable
        window.select_button.setChecked(True)
        assert not window.view.fixed_editable and not window.movable_circle_input.isChecked()
        window.movable_circle_input.setChecked(True)
        assert not window.select_button.isChecked() and window.view.fixed_editable
        window.fixed_circle_button.click()
        assert not window.view.fixed_editable and not window.movable_circle_input.isChecked()
        window.auto_exposure_input.setChecked(True)
        assert not window.exposure_down_button.isEnabled()
    finally:
        window.close()
        application.processEvents()


def test_small_reference_still_has_a_movable_interior(application,good_fit):
    view = BeamView()
    view.resize(700,520)
    view.show()
    try:
        view.set_image(image_frame())
        view.overlays(replace(good_fit,radius_major=3,radius_minor=2))
        view.toggle_fixed_circle()
        view.set_fixed_editable(True)
        drag(application,view,(150,120),(165,130))
        assert np.linalg.norm(view.fixed_fit.boundary_center-[165,130])<1
        assert view.fixed_fit.radius_minor == 2
    finally:
        view.close()


def test_auto_toggle_during_manual_write_waits_for_readback(application,tmp_path):
    window = Window(tmp_path,demo=True)
    window.show()
    entered, release = threading.Event(), threading.Event()
    try:
        wait(application,lambda:window.last_frame is not None and window.exposure.state.stable)
        window.auto_exposure_input.setChecked(False)
        original = window.source.set_exposure
        def delayed(value):
            entered.set()
            assert release.wait(3)
            return original(value)
        window.source.set_exposure = delayed
        window.adjust_exposure(1)
        wait(application,entered.is_set)
        window.auto_exposure_input.setChecked(True)
        window.demo_color.setCurrentIndex(1)
        deadline = time.monotonic()+.15
        while time.monotonic()<deadline:
            application.processEvents()
            time.sleep(.005)
        assert window.pending_exposure
        assert window.exposure.pending_us is None  # No orphaned auto request.
        release.set()
        wait(application,lambda:window.exposure.state.stable and not window.pending_exposure and window.exposure.pending_us is None)
        assert window.exposure.enabled
    finally:
        release.set()
        window.close()
        application.processEvents()
