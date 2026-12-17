"""Render the current split height/collimation workflow, using simulation only.

The former combined-mode tutorial is superseded. Formal workflow assertions live
in tests/test_ui_level.py and tests/test_height_plugins.py.
"""
from __future__ import annotations
import argparse
import html
import json
import os
import time
from datetime import datetime
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')

from PySide6.QtWidgets import QApplication, QPushButton
from PySide6.QtGui import QFont, QFontDatabase
from beamic_pro.app import Window, configure_application


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    output = args.output or root/'reports'/('height-layout-'+datetime.now().strftime('%Y%m%d-%H%M%S'))
    output.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    # The offscreen platform has no Windows font database in the sandbox.
    # Register a local font for readable tutorial images, without touching OS settings.
    font_path = Path(os.environ.get('WINDIR', 'C:/Windows'))/'Fonts/msyh.ttc'
    if font_path.exists():
        font_id = QFontDatabase.addApplicationFont(str(font_path))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            app.setFont(QFont(families[0], 10))
    configure_application(app)
    w = Window(output/'state', demo=True)
    w.show()
    images, sizes = [], {}

    def wait(predicate, timeout=20):
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            time.sleep(.004)
        raise AssertionError(str(w.plugin_states)+w.log.toPlainText())

    def state(identity):
        return w.plugin_states.get(identity, {}).get('data', {})

    def snapshot(label):
        # Allow queued layout requests after changing wrapped status text.
        until = time.monotonic()+.12
        while time.monotonic() < until:
            app.processEvents()
            time.sleep(.004)
        path = output/f'{len(images)+1:02d}.png'
        assert w.grab().save(str(path))
        images.append(dict(label=label, file=path.name))
        sizes[label] = dict(window=[w.width(), w.height()], image_view=[w.view.width(), w.view.height()])

    try:
        wait(lambda: w.capture_ready and w.exposure.state.stable and w.last_fit is not None)
        snapshot('首页：插件栏展开')
        w.sidebar_button.click()
        snapshot('首页：插件栏收起')
        w.radius_options.button.click()
        snapshot('首页：插件栏与束腰栏收起')
        w.radius_options.button.click()
        w.sidebar_button.click()
        for identity, label in [('level', '单镜光高：仅距离比'), ('collimation', '独立准直设置')]:
            panel = w.plugin_panels[identity]
            panel.buttons['activate'].click()
            wait(lambda: 'configure' in panel.buttons and panel.controls['pixel_pitch_um'].value()==20
                 and w.exposure.state.stable)
            snapshot(label)
            w.stop_plugin(identity)
        panel = w.double_height_panel
        panel.buttons['activate'].click()
        wait(lambda: 'configure' in panel.buttons and panel.controls['pixel_pitch_um'].value()==20
             and w.exposure.state.stable)
        snapshot('双镜标准光高设置')
        panel.buttons['configure'].click()
        wait(lambda: state('double_height').get('stage')=='reference')
        for stage, next_stage in [('reference','far'), ('far','near'), ('near','move_far')]:
            panel.buttons['record'].click()
            wait(lambda: state('double_height').get('stage')==next_stage)
            snapshot('双镜：已记录 '+stage)
        panel.buttons['at_far'].click()
        wait(lambda: state('double_height').get('stage')=='m2')
        buttons = w.double_height_demo.findChildren(QPushButton)
        up = next(b for b in buttons if b.text()=='光斑上移')
        down = next(b for b in buttons if b.text()=='光斑下移')
        for _ in range(82):
            down.click()
        wait(lambda: state('double_height').get('reached'))
        snapshot('双镜：CCD2调M2到位')
        panel.buttons['confirm_near'].click()
        wait(lambda: state('double_height').get('stage')=='m1')
        w.double_height_mirror.setCurrentIndex(1)
        for _ in range(95):
            up.click()
        wait(lambda: state('double_height').get('reached'))
        snapshot('双镜：CCD2调M1到位')
        panel.buttons['confirm_far'].click()
        wait(lambda: state('double_height').get('stage')=='verify_far')
        for next_stage in ['verify_near','done']:
            panel.buttons['record'].click()
            wait(lambda: state('double_height').get('stage')==next_stage)
        assert state('double_height')['result']['passed']
        snapshot('双镜：CCD2与CCD1复测通过（模拟）')
        result = dict(simulated=True, hardware_test=False, images=images, sizes=sizes,
                      double_height=state('double_height'))
        (output/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        page = ['<!doctype html><meta charset="utf-8"><title>光高插件与首页布局</title>',
                '<style>body{font:16px sans-serif;background:#111c2d;color:#e1eaf3;max-width:1400px;margin:auto}img{max-width:100%}</style>',
                '<h1>光高插件与首页布局</h1><p>全部为内存模拟图像，没有连接或操作CCD；不代表实机精度验收。</p>']
        for item in images:
            page.append('<h2>'+html.escape(item['label'])+'</h2><img src="'+item['file']+'">')
        (output/'index.html').write_text('\n'.join(page), encoding='utf-8')
        print(output)
        print(json.dumps(sizes, ensure_ascii=False))
    finally:
        w.close()
        app.processEvents()


if __name__ == '__main__':
    main()
