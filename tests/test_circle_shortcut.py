from dataclasses import replace

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QLineEdit

from beamic_pro.app import Window


def prepare(window, application, fit):
    window.show()  # QT_QPA_PLATFORM=offscreen in tests; never a foreground window.
    window.view.overlays(fit)
    window.view.set_fit_freshness(True, 0)
    window.update_circle_button()
    window.view.setFocus()
    application.processEvents()


def test_space_freezes_and_releases_without_stopping_live_updates(application, tmp_path, good_fit):
    window = Window(tmp_path)
    try:
        prepare(window, application, good_fit)
        capture = window.capture = object()
        exposure_enabled = window.exposure.enabled
        assert window.fixed_circle_button.text() == "光圈已跟随"
        QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space)
        assert window.view.fixed_fit is good_fit
        assert window.fixed_circle_button.text() == "光圈已固定"
        current = replace(good_fit, frame_id=2, center_x=190)
        window.view.overlays(current)
        assert window.view.current_fit is current and window.view.fixed_fit is good_fit
        QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space)
        assert window.view.fixed_fit is None and window.view.current_fit is current
        assert window.fixed_circle_button.text() == "光圈已跟随"
        assert window.capture is capture and window.exposure.enabled == exposure_enabled
        assert not window.pending_exposure and not window.manual_exposure_history
    finally:
        window.close()


def test_holding_space_toggles_once_and_focused_button_cannot_double_toggle(application, tmp_path, good_fit):
    window = Window(tmp_path)
    try:
        prepare(window, application, good_fit)
        window.fixed_circle_button.setFocus()
        application.processEvents()
        QTest.keyPress(window.fixed_circle_button, Qt.Key.Key_Space)
        assert window.view.fixed_fit is good_fit
        for _ in range(5):
            for kind in (QEvent.Type.KeyRelease, QEvent.Type.KeyPress):
                application.sendEvent(window.fixed_circle_button,
                    QKeyEvent(kind, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " ", True, 1))
                assert window.view.fixed_fit is good_fit
        QTest.keyRelease(window.fixed_circle_button, Qt.Key.Key_Space)
        assert window.view.fixed_fit is good_fit
        QTest.keyClick(window.fixed_circle_button, Qt.Key.Key_Space)
        assert window.view.fixed_fit is None
    finally:
        window.close()


def test_space_keeps_typing_and_spinbox_input_and_modifier_combinations(application, tmp_path, good_fit):
    window = Window(tmp_path)
    editor = QLineEdit(window)
    try:
        prepare(window, application, good_fit)
        editor.show()
        editor.setFocus()
        application.processEvents()
        QTest.keyClick(editor, Qt.Key.Key_Space)
        assert editor.text() == " " and window.view.fixed_fit is None
        window.lg_order_input.setFocus()
        application.processEvents()
        QTest.keyClick(window.lg_order_input, Qt.Key.Key_Space)
        assert window.view.fixed_fit is None
        window.view.setFocus()
        application.processEvents()
        QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
        assert window.view.fixed_fit is None
        # A modal belongs to its own window; Space there cannot change the main reference.
        dialog = QDialog(window)
        try:
            QTest.keyClick(dialog, Qt.Key.Key_Space)
            assert window.view.fixed_fit is None
        finally:
            dialog.close()
    finally:
        window.close()


def test_space_does_not_change_exposure_checkbox_when_it_has_focus(application, tmp_path, good_fit):
    window = Window(tmp_path)
    try:
        prepare(window, application, good_fit)
        window.auto_exposure_input.setFocus()
        application.processEvents()
        assert window.auto_exposure_input.isChecked()
        QTest.keyClick(window.auto_exposure_input, Qt.Key.Key_Space)
        assert window.view.fixed_fit is good_fit
        assert window.auto_exposure_input.isChecked() and window.exposure.enabled
        QTest.keyClick(window.auto_exposure_input, Qt.Key.Key_Space)
        assert window.view.fixed_fit is None
        assert window.auto_exposure_input.isChecked() and window.exposure.enabled
    finally:
        window.close()


def test_no_new_lock_without_valid_fresh_fit_but_existing_lock_can_be_released(application, tmp_path, good_fit):
    window = Window(tmp_path)
    try:
        prepare(window, application, good_fit)
        for fit, age, failed in ((None, 0, False), (replace(good_fit, valid=False), 0, True),
                                 (good_fit, 3, False)):
            window.view.overlays(fit)
            window.view.set_fit_freshness(False, age, failed)
            window.update_circle_button()
            QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space)
            assert window.view.fixed_fit is None
        window.view.overlays(good_fit)
        window.view.set_fit_freshness(True, 0)
        window.update_circle_button()
        QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space)
        assert window.view.fixed_fit is good_fit
        window.view.overlays(None)
        QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space)
        assert window.view.fixed_fit is None
        window.auto_circle.setChecked(False)
        window.view.overlays(good_fit)
        QTest.keyClick(window.view.viewport(), Qt.Key.Key_Space)
        assert window.view.fixed_fit is None
    finally:
        window.close()
