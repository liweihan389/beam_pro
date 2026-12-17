from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

import argparse
import hashlib
import json
import math
import sys
import threading
import time
import zipfile
from collections import deque
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from packaging.version import InvalidVersion, Version
from beamic_sdk.alignment import Geometry
from PySide6.QtCore import QEvent, QObject, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QSpinBox,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .bridge_client import BridgeClient
from .camera_settings import CameraSettings
from .diagnostics import DiagnosticRecorder
from .disclosure import Disclosure
from .display import DisplaySettings
from .exposure import ExposureController
from .manual_exposure import adjust_manual_exposure, format_exposure
from .fitting import FitSettings, fit_beam
from .beam_locator import SpotLocalizer
from .measurement import Capture
from .plugin_panel import PluginPanel
from .plugin_runtime import PluginProcess
from .plugin_store import PluginStore
from .preview import PreviewFrame
from .preview_presence import PreviewPresenceWorker
from .radius_readout import RadiusReadout, RadiusSettings, radius_readout, radius_text
from .simulator import Simulator
from .stream import AdaptiveRate, Latest, RateMeter, SharedPublisher
from .view import BeamView


def assets_root():
    if os.environ.get("BEAMIC_PRO_ASSETS"):
        return Path(os.environ["BEAMIC_PRO_ASSETS"])
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "assets"
    return Path(__file__).resolve().parents[2]


class Signals(QObject):
    frame_available = Signal()
    fit_ready = Signal(object)
    plugin_event = Signal(str, object)
    bridge_event = Signal(object)
    operation = Signal(object)


class Window(QMainWindow):
    def __init__(self, data_dir=None, demo=False, localization_interval=0.0, *, preview_optimizations=True):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("beamic pro · 光学实验助手")
        self.resize(1360, 860)
        self.assets = assets_root()
        self.development = not getattr(sys, "frozen", False) and not os.environ.get("BEAMIC_PRO_BUNDLED")
        root = Path(data_dir) if data_dir else Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
        os.environ.setdefault('MPLCONFIGDIR', str(root / 'cache' / 'matplotlib'))
        self.settings_path = root / "spot-settings.json"
        self.camera_settings_path = root / "camera-settings.json"
        self.camera_settings = CameraSettings.load(self.camera_settings_path)
        self.display_settings_path = root / "display-settings.json"
        self.display_settings = DisplaySettings.load(self.display_settings_path)
        self.radius_settings_path = root / "radius-settings.json"
        self.radius_settings = RadiusSettings.load(self.radius_settings_path)
        self.radius_readout = RadiusReadout()
        self.format_switching = False
        self.applied_camera_format = None
        self.format_supported = None
        self.camera_format_times_ms = deque(maxlen=50)
        try:
            self.fit_settings = FitSettings(**json.loads(self.settings_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            self.fit_settings = FitSettings()
        runtime = Path(sys.executable).parent / "runtime" / "python.exe"
        if not self.development and not runtime.exists():
            runtime = Path(sys.executable).parent / "runtime" / "python.exe"
        self.plugin_python = Path(os.environ.get("BEAMIC_PRO_PYTHON", str(Path(sys.executable) if self.development else runtime)))
        if self.plugin_python.name.lower() == "pythonw.exe":
            self.plugin_python = self.plugin_python.with_name("python.exe")
        wheels = sorted((self.assets / "wheels").glob("beamic_pro_sdk-*.whl"))
        self.store = PluginStore(root / "plugins", self.plugin_python, wheels[-1] if wheels else self.assets / "sdk")
        self.source = None
        self.source_generation = 0
        self.bridge_paths = None
        self.bridge_connecting = False
        self.hotplug_pending = False
        self.hotplug_suspended = False
        self.hotplug_next_check = 0.
        self.bridge_ready_at = 0.
        self.preferred_camera = None
        self.selection_generation = 0
        self.frames = Latest()
        self.jobs = Latest()
        self.signals = Signals(self)
        self.signals.frame_available.connect(self.consume_available_frame, Qt.ConnectionType.QueuedConnection)
        self.signals.fit_ready.connect(self.fit_result)
        self.signals.plugin_event.connect(self.plugin_event)
        self.signals.bridge_event.connect(self.bridge_event)
        self.signals.operation.connect(self.operation)
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.recorder = DiagnosticRecorder(lambda state: self.signals.operation.emit({"kind": "diagnostic_status", "state": state}))
        self.analyzer_stop = threading.Event()
        self.localization_diagnostics = deque(maxlen=200)
        self.analyzer = threading.Thread(target=self.analyze, daemon=True)
        self.analyzer.start()
        self.exposure = ExposureController()
        self.preview_presence_worker = PreviewPresenceWorker()
        self.preview_optimizations = bool(preview_optimizations)
        self.ui_frame_timings = deque(maxlen=512)
        self.exposure_times_ms = deque(maxlen=200)
        self.rate = AdaptiveRate()
        self.received_rate, self.fit_rate, self.display_rate = RateMeter(), RateMeter(), RateMeter()
        self.latencies = deque(maxlen=200)
        self.callback_display_latencies = deque(maxlen=200)
        self.last_frame = self.last_fit = None
        self.last_fit_frame = None
        self.last_frame_ns = 0
        self.last_fit_ns = 0
        self.last_good_fit = None
        self.last_good_fit_ns = 0
        self.last_stable_fit_ns = 0
        self.fit_times_ms = deque(maxlen=200)
        self.localization_interval_s = max(0., float(localization_interval))
        self.processed_rate = RateMeter(max(10., 3 * self.localization_interval_s))
        self.last_analysis_started = -float('inf')
        self.analysis_starts = deque(maxlen=200)
        self.last_control_generation = 0
        self.coordinate_key = None
        self.capture = None
        self.capture_owner = None
        self.pending_exposure = False
        self.manual_exposure_history = deque(maxlen=100)
        self.last_control_error = None
        self.camera_phase = "disconnected"
        self.control_history = deque(maxlen=50)
        self.restarting = False
        self.publisher = SharedPublisher()
        self.plugins = {}
        self.interactive = None
        self.plugin_states = {}
        self.overlays = {}
        self.capture_ready = False
        self.capabilities = {}
        self.control_report = None
        self.installing = False
        self.closing = False
        self.build_ui()
        QApplication.instance().installEventFilter(self)
        self.reload_plugins()
        self.tick_timer = QTimer(self)
        self.tick_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.tick_timer.timeout.connect(self.tick)
        self.tick_timer.start(10)
        self.set_preview_optimizations(self.preview_optimizations)
        self.last_render = 0
        self.next_render = 0
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.update_status)
        self.status_timer.start(500)
        if demo:
            QTimer.singleShot(0, self.connect_demo)

    def set_preview_optimizations(self, enabled):
        """Internal A/B switch; both paths use the same numeric camera data."""
        self.preview_optimizations = bool(enabled)
        self.frames.set_notify(self.signals.frame_available.emit if enabled else None)
        self.view.reuse_overlay_items = bool(enabled)
        self.preview_presence_worker.reset()
        self.exposure.preview_presence_provider = self.preview_presence_worker.get if enabled else None
        self.exposure.preview_presence_reset = self.preview_presence_worker.reset if enabled else None
        self.exposure.preview_presence = None
        if enabled and isinstance(self.source, BridgeClient):
            self.tick_timer.stop()
        else:
            self.tick_timer.start(10)

    def consume_available_frame(self):
        self.frames.acknowledge_notification()
        if self.preview_optimizations and not self.closing:
            self.tick()

    def enqueue_frame(self, generation, frame):
        frame.metadata['ui_mailbox_put_perf_ns'] = time.perf_counter_ns()
        self.frames.put((generation, frame))

    def build_ui(self):
        container = QWidget()
        self.setCentralWidget(container)
        outer = QVBoxLayout(container)
        header = QHBoxLayout()
        title = QLabel("beamic pro")
        title.setStyleSheet("font-size:21px; font-weight:700; color:#7ce5cb")
        header.addWidget(title)
        self.source_label = QLabel("尚未连接")
        header.addWidget(self.source_label, 1)
        demo_button = QPushButton("模拟光路")
        demo_button.clicked.connect(self.connect_demo)
        real_button = QPushButton("连接 BeamMic")
        real_button.clicked.connect(self.connect_real)
        header.addWidget(demo_button)
        header.addWidget(real_button)
        restart_button = self.restart_button = QPushButton("开始采集／刷新预检")
        restart_button.clicked.connect(self.restart_real_capture)
        header.addWidget(restart_button)
        self.pause_button = QPushButton("暂停采集／记录")
        self.pause_button.setEnabled(False)
        self.pause_button.clicked.connect(self.pause_real_capture)
        header.addWidget(self.pause_button)
        self.sidebar_button = QPushButton("收起插件栏 ›")
        self.sidebar_button.setCheckable(True)
        self.sidebar_button.toggled.connect(self.toggle_sidebar)
        header.addWidget(self.sidebar_button)
        outer.addLayout(header)
        capture_controls = QWidget()
        controls = QHBoxLayout(capture_controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(QLabel("目标新帧率"))
        self.fps_input = QDoubleSpinBox()
        self.fps_input.setRange(1, 500)
        self.fps_input.setValue(20)
        self.fps_input.setSuffix(" FPS")
        self.fps_input.valueChanged.connect(self.change_rate)
        controls.addWidget(self.fps_input)
        controls.addWidget(QLabel("定位间隔"))
        self.localization_input = QDoubleSpinBox()
        self.localization_input.setRange(0, 60)
        self.localization_input.setDecimals(2)
        self.localization_input.setSingleStep(.5)
        self.localization_input.setSuffix(" s")
        self.localization_input.setValue(self.localization_interval_s)
        self.localization_input.setToolTip("0 为连续计算；仅定位按此间隔处理最新原图。预览与曝光独立运行，正式记录仍需逐个完成有效定位样本。")
        self.localization_input.valueChanged.connect(self.change_localization_interval)
        controls.addWidget(self.localization_input)
        self.mode = QComboBox()
        self.mode.addItems(["测量 · 未饱和", "找光 · 未饱和"])
        self.mode.currentIndexChanged.connect(self.change_mode)
        controls.addWidget(self.mode)
        self.auto_exposure_input = QCheckBox("曝光稳定")
        self.auto_exposure_input.setChecked(True)
        self.auto_exposure_input.setToolTip("初次无光斑时按50 ms阶梯搜索，最高400 ms或设备上限；跟踪后短暂失光先保持曝光，连续3帧确认后最多加倍搜索。饱和时曝光减半，大面积饱和降至1/4；过弱时回补并保留饱和余量。信号充足且未饱和便保持当前档位，98%仅作参考；连续3帧后稳定。框选不改变全图曝光统计，曝光切换仍丢弃过渡帧。未知逐帧曝光/量程时仅控制预览，不开放正式测量。关闭后保持当前曝光。")
        self.auto_exposure_input.toggled.connect(self.change_auto_exposure)
        self.preview_priority_input = QCheckBox("优先刷新")
        self.preview_priority_input.setChecked(True)
        self.preview_priority_input.setToolTip("保持请求帧率；设备或接口较慢时实报收到的快照率，仅显示本身持续过慢时降档。")
        controls.addWidget(self.preview_priority_input)
        select_button = self.select_button = QPushButton("框选主光斑")
        select_button.setCheckable(True)
        clear_button = QPushButton("清除框选")
        clear_button.clicked.connect(self.clear_selection)
        controls.addWidget(select_button)
        controls.addWidget(clear_button)
        self.capture_options = Disclosure("采集参数与主光斑选择", capture_controls)
        outer.addWidget(self.capture_options)
        exposure_row = QHBoxLayout()
        exposure_row.addWidget(self.auto_exposure_input)
        exposure_row.addWidget(QLabel("曝光"))
        self.exposure_value_label = QLabel("—")
        self.exposure_value_label.setMinimumWidth(100)
        self.exposure_value_label.setStyleSheet("font-size:18px; font-weight:600; color:#7ce5cb")
        exposure_row.addWidget(self.exposure_value_label)
        self.exposure_down_button = QPushButton("↓ −10%")
        self.exposure_up_button = QPushButton("↑ +10%")
        for button, direction in ((self.exposure_down_button, -1), (self.exposure_up_button, 1)):
            button.setEnabled(False)
            button.setToolTip("关闭曝光稳定后可用；上下方向键同效。优先调整10%，无变化则以10 μs请求边界寻找下一可用档位，以实际回读为准。输入框内保留原有方向键功能。")
            button.clicked.connect(lambda checked=False, step=direction: self.adjust_exposure(step))
            exposure_row.addWidget(button)
        self.exposure_label = QLabel("等待图像；关闭曝光稳定后用 ↑ / ↓ 手动调节")
        self.exposure_label.setWordWrap(True)
        exposure_row.addWidget(self.exposure_label, 1)
        outer.addLayout(exposure_row)
        splitter = self.main_splitter = QSplitter()
        splitter.setChildrenCollapsible(False)
        self.view = BeamView()
        self.view.set_display_mode(self.display_settings.mode)
        self.view.roi_selected.connect(self.select_roi)
        self.view.frame_painted.connect(self.painted)
        self.view.reference_changed.connect(self.update_circle_button)
        select_button.toggled.connect(self.view.enable_selection)
        image_panel = QWidget()
        image_layout = QVBoxLayout(image_panel)
        image_layout.setContentsMargins(0, 0, 0, 0)
        circle_row = QHBoxLayout()
        circle_controls = QHBoxLayout()
        self.auto_circle = QCheckBox("自动定圈")
        self.auto_circle.setChecked(True)
        self.auto_circle.toggled.connect(self.change_auto_circle)
        circle_controls.addWidget(self.auto_circle)
        self.fixed_circle_button = QPushButton("光圈已跟随")
        self.fixed_circle_button.setToolTip("空格或点击：固定当前光圈／恢复跟随。长按空格只切换一次；输入框、列表及下拉框内保留原有键盘用途。没有有效新定位时不能新固定光圈。")
        self.fixed_circle_button.setEnabled(False)
        self.fixed_circle_button.clicked.connect(self.toggle_fixed_circle)
        circle_controls.addWidget(self.fixed_circle_button)
        circle_row.addLayout(circle_controls)
        self.fixed_options = QWidget()
        fixed_options_layout = QHBoxLayout(self.fixed_options)
        fixed_options_layout.setContentsMargins(4, 0, 8, 0)
        self.track_center_input = QCheckBox("追踪新光斑中心")
        self.track_center_input.setChecked(True)
        self.track_center_input.setToolTip("显示最新有效定位中心，不保留轨迹；非同帧时标出帧龄，失败或超过2秒隐藏。关闭后定位和测量仍继续。")
        self.connect_centers_input = QCheckBox("连接新光斑中心与光圈中心")
        self.connect_centers_input.setToolTip("连接最新有效定位中心与参考圈中心；非同帧用虚线并标出帧龄。可独立于追踪标记开启；过期、失败或曝光切换时隐藏。")
        self.movable_circle_input = QCheckBox("可移动圈")
        self.movable_circle_input.setToolTip("拖动圈内移动；拖动边缘或滚轮等比例缩放。Ctrl+滚轮缩放画面。取消勾选锁定参考圈；不改变实时定位或测量结果。")
        self.movable_circle_input.toggled.connect(self.change_movable_circle)
        fixed_options_layout.addWidget(self.movable_circle_input)
        fixed_options_layout.addWidget(self.track_center_input)
        fixed_options_layout.addWidget(self.connect_centers_input)
        self.track_center_input.toggled.connect(self.change_fixed_display)
        self.connect_centers_input.toggled.connect(self.change_fixed_display)
        circle_row.addWidget(self.fixed_options)
        self.fixed_options.hide()
        self.circle_note = QLabel("拟合圈标出边界及中心，颜色不代替拟合边界。\n实际定位和测量持续更新。")
        self.circle_note.setWordWrap(True)
        circle_row.addStretch()
        image_layout.addLayout(circle_row)
        self.display_note = QLabel()
        self.display_note.setWordWrap(True)
        self.update_display_status()
        image_layout.addWidget(self.view, 1)
        self.radius_group = QGroupBox()
        radius_layout = QVBoxLayout(self.radius_group)
        radius_row = QHBoxLayout()
        radius_row.addWidget(QLabel("模式"))
        self.radius_mode_input = QComboBox()
        self.radius_mode_input.addItem("LG 模式", "lg")
        self.radius_mode_input.addItem("高斯 LG(0,0)", "gaussian")
        self.radius_mode_input.setCurrentIndex(0 if self.radius_settings.mode == "lg" else 1)
        radius_row.addWidget(self.radius_mode_input)
        radius_row.addWidget(QLabel("拓扑荷 l"))
        self.lg_order_input = QSpinBox()
        self.lg_order_input.setRange(-1000, 1000)
        self.lg_order_input.setKeyboardTracking(False)
        self.lg_order_input.setValue(self.radius_settings.azimuthal_order)
        self.lg_order_input.setToolTip("手动输入LG拓扑荷整数l；正负号不改变强度半径。程序不自动识别横模。")
        radius_row.addWidget(self.lg_order_input)
        radius_row.addWidget(QLabel("径向阶 p"))
        self.lg_radial_input = QSpinBox()
        self.lg_radial_input.setRange(0, 1000)
        self.lg_radial_input.setKeyboardTracking(False)
        self.lg_radial_input.setValue(self.radius_settings.radial_order)
        self.lg_radial_input.setToolTip("默认p=0；有径向节点的LG模式请填写对应的非负整数p。")
        radius_row.addWidget(self.lg_radial_input)
        radius_row.addStretch()
        radius_layout.addLayout(radius_row)
        self.fit_label = QLabel("等待有效二阶矩定位；在束腰面时w为束腰半径w₀。")
        self.fit_label.setWordWrap(True)
        self.fit_label.setToolTip("按指定纯LG模式计算：w=(D4σ直径/2)×采集像元间距÷成像倍率÷√(2p+|l|+1)。主值是长短轴w的平方平均根；不是亮环峰值半径。CCD不在束腰面时只表示当前面的w(z)，不能由单帧确定最小束腰。像元预设不是标定，正式测量验证条件保持有效。")
        radius_layout.addWidget(self.fit_label)
        self.radius_options = Disclosure("束腰半径（μm）", self.radius_group, expanded=True)
        image_layout.addWidget(self.radius_options)
        self.metrics_label = QLabel("新帧 0 FPS · 有效拟合 0 FPS · 显示 0 FPS")
        self.metrics_label.setWordWrap(True)
        image_layout.addWidget(self.metrics_label)
        details_body = QWidget()
        details_layout = QVBoxLayout(details_body)
        details_layout.setContentsMargins(0, 0, 0, 0)
        details_layout.addWidget(self.circle_note)
        details_layout.addWidget(self.display_note)
        self.detail_metrics = QLabel()
        self.detail_metrics.setWordWrap(True)
        details_layout.addWidget(self.detail_metrics)
        self.image_details = Disclosure("显示说明与性能详情", details_body)
        image_layout.addWidget(self.image_details)
        splitter.addWidget(image_panel)
        self.tabs = QTabWidget()
        self.tabs.setMinimumWidth(320)
        self.tabs.setMaximumWidth(480)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.setElideMode(Qt.TextElideMode.ElideNone)
        experiment = QWidget()
        layout = QVBoxLayout(experiment)
        self.alignment_notice = QLabel("DM固定 · 只调蓝光两面反射镜\n光路：M1远镜 → M2近镜 → DM → CCD\n调节顺序：先M2，再M1；红光光路保持固定。")
        self.alignment_notice.setWordWrap(True)
        self.alignment_notice.setStyleSheet("color:#7ce5cb; font-weight:600")
        layout.addWidget(self.alignment_notice)
        geometry_group = QGroupBox("沿光路累计的距离（毫米）")
        form = QFormLayout(geometry_group)
        self.geometry_inputs = {}
        for key, label, value in [("z_near", "DM → 近处测量", 100), ("z_far", "DM → 远处测量", 900),
                                  ("mirror_near", "M2近反射镜 → DM", 120), ("mirror_far", "M1远反射镜 → DM", 400)]:
            spin = QDoubleSpinBox()
            spin.setRange(0, 100000)
            spin.setDecimals(2)
            spin.setValue(value)
            form.addRow(label, spin)
            self.geometry_inputs[key] = spin
        self.alignment_parameters = Disclosure("光路距离参数", geometry_group, expanded=True)
        layout.addWidget(self.alignment_parameters)
        start = QPushButton("开始双镜合束（DM固定）")
        start.clicked.connect(self.start_alignment)
        layout.addWidget(start)
        self.guidance_title = QLabel("操作引导")
        self.guidance_title.setStyleSheet("font-size:17px; font-weight:600")
        self.guidance_text = QLabel("DM和红光光路保持固定。保持相机方向和倍率一致，输入距离后开始，按照提示轮流遮挡红蓝光。")
        self.guidance_text.setWordWrap(True)
        layout.addWidget(self.guidance_title)
        layout.addWidget(self.guidance_text)
        self.action_panel = QWidget()
        self.action_layout = QVBoxLayout(self.action_panel)
        self.action_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.action_panel)
        self.capture_label = QLabel("")
        self.capture_label.setWordWrap(True)
        layout.addWidget(self.capture_label)
        self.demo_group = QGroupBox("模拟光路操作（不连接硬件）")
        demo_layout = QVBoxLayout(self.demo_group)
        row = QHBoxLayout()
        self.demo_plane, self.demo_color = QComboBox(), QComboBox()
        self.demo_plane.addItems(["相机在近处", "相机在远处"])
        self.demo_color.addItems(["显示红光（遮蓝）", "显示蓝光（遮红）"])
        self.demo_plane.currentIndexChanged.connect(self.sim_selection)
        self.demo_color.currentIndexChanged.connect(self.sim_selection)
        row.addWidget(self.demo_plane)
        row.addWidget(self.demo_color)
        demo_layout.addLayout(row)
        row = QHBoxLayout()
        self.demo_mirror = QComboBox()
        self.demo_mirror.addItems(["调M2近反射镜", "调M1远反射镜"])
        row.addWidget(self.demo_mirror)
        for label, dx, dy in [("←", -1, 0), ("→", 1, 0), ("↑", 0, -1), ("↓", 0, 1)]:
            button = QPushButton(label)
            button.setAutoRepeat(True)
            button.clicked.connect(lambda checked=False, x=dx, y=dy: self.sim_move(x, y))
            row.addWidget(button)
        demo_layout.addLayout(row)
        layout.addWidget(self.demo_group)
        self.demo_group.hide()
        layout.addStretch()
        self.tabs.addTab(experiment, "合束引导")
        self.waist_panel = PluginPanel(self.waist_action)
        self.tabs.addTab(self.waist_panel, "束腰测量")
        self.level_panel = PluginPanel(lambda action, values: self.panel_action("level", action, values),
                                       identity="level", title="单镜光高")
        self.tabs.addTab(self.level_panel, "单镜光高")
        self.collimation_panel = PluginPanel(lambda action, values: self.panel_action("collimation", action, values),
                                             identity="collimation", title="准直")
        self.tabs.addTab(self.collimation_panel, "准直")
        self.double_height_panel = PluginPanel(lambda action, values: self.panel_action("double_height", action, values),
                                               identity="double_height", title="双镜标准光高")
        self.tabs.addTab(self.double_height_panel, "双镜光高")
        self.plugin_panels = {"waist": self.waist_panel, "level": self.level_panel,
                              "collimation": self.collimation_panel, "double_height": self.double_height_panel}
        self.level_demo = QGroupBox("模拟单镜／coupler（不控制硬件）")
        demo_form = QFormLayout(self.level_demo)
        self.level_position = QDoubleSpinBox()
        self.level_position.setRange(0, 100000)
        self.level_position.setValue(100)
        self.level_position.setSuffix(" mm")
        self.level_position.valueChanged.connect(self.level_sim_change)
        demo_form.addRow("反射点 → 模拟CCD", self.level_position)
        self.level_focus = QDoubleSpinBox()
        self.level_focus.setRange(-1, 1.5)
        self.level_focus.setDecimals(2)
        self.level_focus.setSingleStep(.05)
        self.level_focus.setValue(.9)
        self.level_focus.valueChanged.connect(self.level_sim_change)
        demo_form.addRow("模拟调焦量（任意刻度）", self.level_focus)
        row = QHBoxLayout()
        for title, direction in [("光斑上移", -1), ("光斑下移", 1)]:
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, d=direction: self.level_sim_mirror(d))
            row.addWidget(button)
        demo_form.addRow(row)
        self.level_panel.widget().layout().insertWidget(4, self.level_demo)
        self.level_demo.hide()
        self.double_height_demo = QGroupBox("模拟双镜（不控制硬件）")
        double_demo_layout = QHBoxLayout(self.double_height_demo)
        self.double_height_mirror = QComboBox()
        self.double_height_mirror.addItems(["M2 下游镜", "M1 上游镜"])
        double_demo_layout.addWidget(self.double_height_mirror)
        for label, direction in [("光斑上移", -1), ("光斑下移", 1)]:
            button = QPushButton(label)
            button.clicked.connect(lambda checked=False, d=direction: self.double_height_sim_mirror(d))
            double_demo_layout.addWidget(button)
        self.double_height_panel.widget().layout().insertWidget(4, self.double_height_demo)
        self.double_height_demo.hide()
        library = QWidget()
        library_layout = QVBoxLayout(library)
        library_layout.addWidget(QLabel("本地插件 · 共用独立的插件依赖环境"))
        self.plugin_list = QListWidget()
        self.plugin_list.currentItemChanged.connect(self.select_plugin)
        library_layout.addWidget(self.plugin_list)
        row = QHBoxLayout()
        for label, callback in [("启用", self.enable_selected), ("停用", self.disable_selected), ("卸载", self.uninstall_selected)]:
            button = QPushButton(label)
            button.clicked.connect(callback)
            row.addWidget(button)
        library_layout.addLayout(row)
        install_button = QPushButton("导入插件包并安装依赖…")
        install_button.clicked.connect(self.import_package)
        library_layout.addWidget(install_button)
        self.plugin_detail = QLabel("选择插件查看结果。安装失败会保留现有共享环境。")
        self.plugin_detail.setWordWrap(True)
        library_layout.addWidget(self.plugin_detail)
        self.tabs.addTab(library, "插件库")
        settings_panel = QWidget()
        settings_layout = QFormLayout(settings_panel)
        self.display_mode_input = QComboBox()
        self.display_mode_input.addItem("固定量程 · 饱和参考为白（默认）", "fixed")
        self.display_mode_input.addItem("自动拉伸 · 查看弱光斑", "auto")
        self.display_mode_input.setCurrentIndex(0 if self.display_settings.mode == "fixed" else 1)
        self.display_mode_input.setToolTip("固定量程：黑点为0，达到设备量程或预览饱和参考值才显示白色，降低曝光时画面随之变暗。缺少参考值时会提示，需手动选择自动拉伸。自动拉伸以当前显示峰值为白色，也会放大弱信号和背景噪声。只改变显示，拟合圈及曝光判断仍使用原始数据。设置自动保存。")
        self.display_mode_input.currentIndexChanged.connect(self.change_display_mode)
        settings_layout.addRow("图像显色", self.display_mode_input)
        self.pixel_preset_input = QComboBox()
        self.pixel_preset_input.addItem("自动识别当前相机", "auto")
        self.pixel_preset_input.addItem("SP932U · 原生像元3.45 μm", "SP932U")
        self.pixel_preset_input.setCurrentIndex(0 if self.radius_settings.pixel_preset == "auto" else 1)
        self.pixel_preset_input.setToolTip("SP932U的原生像元预存为3.45 μm。2×2采集像元为6.90 μm；已有帧像元参数时优先使用，不重复乘分箱倍率。只用于尺寸显示，不证明像元或倍率已经标定。")
        settings_layout.addRow("像元预设", self.pixel_preset_input)
        self.radius_magnification_input = QDoubleSpinBox()
        self.radius_magnification_input.setRange(.0001, 10000)
        self.radius_magnification_input.setDecimals(4)
        self.radius_magnification_input.setValue(self.radius_settings.magnification)
        self.radius_magnification_input.setKeyboardTracking(False)
        self.radius_magnification_input.setSuffix(" ×")
        self.radius_magnification_input.setToolTip("像面／物面的线性成像倍率，默认1；物面半径等于相机面半径除以此值。")
        settings_layout.addRow("成像倍率", self.radius_magnification_input)
        for control in (self.radius_mode_input, self.pixel_preset_input):
            control.currentIndexChanged.connect(self.change_radius_settings)
        for control in (self.lg_order_input, self.lg_radial_input, self.radius_magnification_input):
            control.valueChanged.connect(self.change_radius_settings)
        self.update_radius_controls()
        self.full_frame_measurement_input = QCheckBox("测量时使用全幅（默认关闭）")
        self.full_frame_measurement_input.setChecked(self.camera_settings.measurement_full_frame)
        self.full_frame_measurement_input.setToolTip("关闭：预览和测量都使用保留完整视野的2×2 binning。开启：测量模式使用全幅，找光模式仍用2×2。切换格式会暂停预览并清空旧框选和测量；全幅速度可能较低。")
        self.full_frame_measurement_input.toggled.connect(self.change_camera_settings)
        settings_layout.addRow(self.full_frame_measurement_input)
        self.hotplug_input = QCheckBox("相机热插拔自动重连（默认开启）")
        self.hotplug_input.setChecked(self.camera_settings.hotplug_enabled)
        self.hotplug_input.setToolTip("连接过相机后，无新帧超过3秒时在后台重新检测。优先恢复原相机；原相机不在场且只有一台时连接该相机；多台时需选择。换相机会清空旧圈、坐标和测量，并重新稳定曝光；手动暂停时不自动重连。")
        self.hotplug_input.toggled.connect(self.change_hotplug)
        settings_layout.addRow(self.hotplug_input)
        self.hotplug_camera_input = QComboBox()
        self.hotplug_camera_input.hide()
        settings_layout.addRow(self.hotplug_camera_input)
        self.hotplug_connect_button = QPushButton("连接所选CCD")
        self.hotplug_connect_button.clicked.connect(self.connect_detected_camera)
        self.hotplug_connect_button.hide()
        settings_layout.addRow(self.hotplug_connect_button)
        self.camera_format_label = QLabel("默认2×2 binning · 保留完整视野")
        self.camera_format_label.setWordWrap(True)
        settings_layout.addRow("相机格式", self.camera_format_label)
        self.algorithm_input = QComboBox()
        self.algorithm_input.addItem('laserbeamsize · 强度质心／D4σ（默认）', 'laserbeamsize')
        self.algorithm_input.addItem('原几何中心 · 圆／椭圆边界（手动备选）', 'geometry')
        self.algorithm_input.setCurrentIndex(0 if self.fit_settings.algorithm == 'laserbeamsize' else 1)
        settings_layout.addRow('定位算法', self.algorithm_input)
        self.center_input = QComboBox()
        self.center_input.addItems(["边界拟合圆／椭圆的中心", "实际光斑区域的面积中心"])
        self.center_input.setCurrentIndex(0 if self.fit_settings.center_mode == "boundary" else 1)
        settings_layout.addRow("定位中心", self.center_input)
        self.boundary_input = QDoubleSpinBox()
        self.boundary_input.setRange(3, 80)
        self.boundary_input.setDecimals(8)
        self.boundary_input.setValue(self.fit_settings.boundary_fraction * 100)
        self.boundary_input.setSuffix(" %")
        settings_layout.addRow("相对强度边界", self.boundary_input)
        exact_boundary = QPushButton("使用精确 1/e² 边界（约13.533528%）")
        self.exact_boundary_button = exact_boundary
        exact_boundary.clicked.connect(self.exact_boundary)
        settings_layout.addRow(exact_boundary)
        self.adaptive_input = QCheckBox("分级定位：8×8粗搜＋局部自适应精校")
        self.adaptive_input.setChecked(self.fit_settings.adaptive_enabled)
        settings_layout.addRow(self.adaptive_input)
        self.sampling_margin_input = QDoubleSpinBox()
        self.sampling_margin_input.setRange(0, 29)
        self.sampling_margin_input.setValue(self.fit_settings.sampling_margin * 100)
        self.sampling_margin_input.setSuffix(" % 工程余量")
        settings_layout.addRow("保守采样余量", self.sampling_margin_input)
        self.sampling_hysteresis_input = QDoubleSpinBox()
        self.sampling_hysteresis_input.setRange(0, 29)
        self.sampling_hysteresis_input.setValue(self.fit_settings.sampling_hysteresis * 100)
        self.sampling_hysteresis_input.setSuffix(" %")
        settings_layout.addRow("升档滞回", self.sampling_hysteresis_input)
        self.adaptive_input.toggled.connect(self.change_fit_settings)
        self.sampling_margin_input.valueChanged.connect(self.change_fit_settings)
        self.sampling_hysteresis_input.valueChanged.connect(self.change_fit_settings)
        explanation = QLabel("默认调用laserbeamsize，计算原数值图像的强度质心和二阶矩D4σ；仅高斯光斑的D4σ椭圆与1/e²边界等效。\n原几何中心算法仅在手动选择后运行，默认算法失败不会自动切换。\n边界百分比、面积中心和分级精校仅适用于几何备选。切换算法会清空当前合束测量；束腰仍使用原始数值帧。")
        explanation.setWordWrap(True)
        settings_layout.addRow(explanation)
        self.center_input.currentIndexChanged.connect(self.change_fit_settings)
        self.boundary_input.valueChanged.connect(self.change_fit_settings)
        self.algorithm_input.currentIndexChanged.connect(self.change_fit_settings)
        self.update_algorithm_controls()
        self.tabs.addTab(settings_panel, "设置")
        diagnostics = QWidget()
        dlayout = QVBoxLayout(diagnostics)
        report_button = QPushButton("导出兼容性／性能报告（不含图像）")
        report_button.clicked.connect(self.save_report)
        dlayout.addWidget(report_button)
        self.diagnostic_enabled = QCheckBox("本机诊断记录（默认关闭，不自动上传）")
        self.diagnostic_enabled.setChecked(False)
        dlayout.addWidget(self.diagnostic_enabled)
        diagnostic_row = QHBoxLayout()
        self.diagnostic_count = QSpinBox()
        self.diagnostic_count.setRange(1, 20)
        self.diagnostic_count.setValue(5)
        diagnostic_row.addWidget(QLabel("原始数值图像张数"))
        diagnostic_row.addWidget(self.diagnostic_count)
        self.diagnostic_button = QPushButton("选择位置并开始记录…")
        self.diagnostic_button.setEnabled(False)
        self.diagnostic_button.clicked.connect(self.start_diagnostics)
        self.diagnostic_enabled.toggled.connect(self.toggle_diagnostics)
        diagnostic_row.addWidget(self.diagnostic_button)
        dlayout.addLayout(diagnostic_row)
        self.diagnostic_status = QLabel("未开启；默认5张，最多20张。仅保存到本机。")
        self.diagnostic_status.setWordWrap(True)
        dlayout.addWidget(self.diagnostic_status)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        dlayout.addWidget(self.log)
        self.tabs.addTab(diagnostics, "状态与预检")
        self.tabs.currentChanged.connect(self.resize_plugin_tab)
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([980, 360])
        self.sidebar_width = 360
        outer.addWidget(splitter, 1)

    def resize_plugin_tab(self, index):
        # Plugin forms wrap instead of stealing half of the image width.
        self.tabs.setMinimumWidth(320)
        self.tabs.setMaximumWidth(480)

    def toggle_sidebar(self, collapsed):
        if collapsed:
            self.sidebar_width = max(320, self.main_splitter.sizes()[1])
        self.tabs.setVisible(not collapsed)
        self.sidebar_button.setText("‹ 展开插件栏" if collapsed else "收起插件栏 ›")
        if not collapsed:
            self.main_splitter.setSizes([max(1, self.main_splitter.width()-self.sidebar_width), self.sidebar_width])

    def log_message(self, message):
        self.log.appendPlainText(time.strftime("%H:%M:%S ") + str(message))
        self.recorder.note({"kind": "log", "message": str(message)[:2000]})

    def toggle_diagnostics(self, enabled):
        self.diagnostic_button.setEnabled(enabled)
        if not enabled:
            self.recorder.stop()

    def start_diagnostics(self):
        if not self.diagnostic_enabled.isChecked() or self.source is None:
            self.diagnostic_status.setText("请开启诊断并先连接相机或模拟光路。")
            return
        folder = QFileDialog.getExistingDirectory(self, "选择本机诊断保存目录")
        if not folder:
            return
        try:
            from . import __version__
            self.recorder.start(folder, self.diagnostic_count.value(), {
                "application_version": __version__, "simulated": isinstance(self.source, Simulator),
                "spot_settings": vars(self.fit_settings),
                "notice": "软件快照序号不是硬件曝光编号；未知曝光保持未知；仅本机保存"})
        except (OSError, RuntimeError, ValueError) as error:
            self.diagnostic_status.setText(str(error))

    def analyze(self):
        localizer = SpotLocalizer()
        while not self.analyzer_stop.wait(0.005):
            if time.monotonic() - self.last_analysis_started < self.localization_interval_s:
                continue
            job = self.jobs.take()
            if job is None:
                continue
            frame, selection, generation, selection_generation, settings = job
            start = time.monotonic()
            profile_started = time.perf_counter()
            self.last_analysis_started = start
            self.analysis_starts.append(start)
            try:
                fit = localizer.fit(frame, selection, settings, identity=(generation, selection_generation))
                self.signals.fit_ready.emit((frame, fit, generation, selection_generation,
                                            time.perf_counter() - profile_started, localizer.diagnostics()))
            except Exception as error:
                self.signals.bridge_event.emit((generation, {"type": "error", "message": "拟合失败：" + str(error)}))

    def begin_source(self):
        self.recorder.stop()
        self.pause_button.setEnabled(False)
        self.source_generation += 1
        self.frames.clear()
        self.jobs.clear()
        self.last_frame = self.last_fit = None
        self.last_fit_frame = None
        self.view.current_fit = None
        self.view.clear_image()
        self.release_fixed_circle()
        self.capture = None
        self.coordinate_key = None
        self.exposure = ExposureController()
        self.set_preview_optimizations(self.preview_optimizations)
        self.tick_timer.start(10)  # Discovery/demo still need their polling fallback.
        self.exposure.set_enabled(self.auto_exposure_input.isChecked())
        self.pending_exposure = False
        self.last_control_error = None
        self.camera_phase = "disconnected"
        self.control_history.clear()
        self.restarting = False
        self.restart_button.setEnabled(True)
        self.capture_ready = False
        self.received_rate, self.fit_rate, self.display_rate = RateMeter(), RateMeter(), RateMeter()
        self.processed_rate = RateMeter(max(10., 3 * self.localization_interval_s))
        self.last_frame_ns = self.last_fit_ns = 0
        self.last_stable_fit_ns = 0
        self.last_good_fit = None
        self.last_good_fit_ns = 0
        self.last_control_generation = 0
        self.fit_times_ms.clear()
        self.last_analysis_started = -float('inf')
        self.analysis_starts.clear()
        self.latencies.clear()
        self.rate.configure(self.fps_input.value())
        self.next_render = 0
        self.control_report = None
        self.format_switching = False
        self.applied_camera_format = None
        self.format_supported = None
        self.callback_display_latencies.clear()
        self.ui_frame_timings.clear()
        self.capabilities = {}
        self.update_exposure_controls()
        self.refresh_radius_readout()
        self.reset_interactive("相机来源已改变，请重新测量")
        return self.source_generation

    def connect_demo(self):
        self.bridge_paths = None
        self.hotplug_suspended = True
        if self.source:
            self.source.close()
        generation = self.begin_source()
        source = Simulator()
        source.rate = self.fps_input.value()
        self.source = source
        self.apply_capabilities(source.capabilities)
        def receive(frame):
            self.recorder.offer(frame)
            self.enqueue_frame(generation, frame)
        source.start(receive,
                     lambda message: self.signals.bridge_event.emit((generation, {"type": "error", "message": message})))
        self.source_label.setText("模拟光路 · 合成数据 · 不连接相机")
        self.demo_group.show()
        self.log_message("已启动内存模拟光路；此结果不属于硬件验收。")

    def connect_real(self):
        default = Path(os.environ.get("BEAMIC_PRO_APP_ROOT", str(Path(sys.executable).parent))) / "bridge" / "BeamMicBridge.exe"
        executable, _ = QFileDialog.getOpenFileName(self, "选择 BeamMicBridge.exe", str(default), "桥接程序 (*.exe)")
        if not executable:
            return
        profile, _ = QFileDialog.getOpenFileName(self, "选择设备配置（默认配置支持预览）", str(self.assets / "bridge"), "设备配置 (*.json)")
        if not profile:
            return
        report_path, _ = QFileDialog.getOpenFileName(self, "选择曝光预检报告（取消将只允许预览）", str(Path(profile).parent), "预检报告 (*.json)")
        self.connect_bridge(executable, profile, report_path)

    def connect_bridge(self, executable, profile, report_path=None, preview_exposure_us=None, auto_preview_exposure=False, selected_source=None):
        """Connect using explicit local paths, with the same verification as the dialog."""
        old_source, self.source = self.source, None
        self.bridge_paths = (Path(executable), Path(profile))
        self.bridge_connecting = True
        self.hotplug_pending = False
        self.hotplug_suspended = False
        self.hotplug_camera_input.hide()
        self.hotplug_connect_button.hide()
        generation = self.begin_source()
        initial_format = self.desired_camera_format()
        if preview_exposure_us is not None:
            self.auto_exposure_input.setChecked(bool(auto_preview_exposure))
        if report_path:
            try:
                report = json.loads(Path(report_path).read_text(encoding="utf-8"))
                digest = hashlib.sha256(Path(profile).read_bytes()).hexdigest()
                if report.get("status") != "ready" or not report.get("control_test_passed") or report.get("simulated") or report.get("profile_sha256") != digest:
                    raise ValueError("预检报告未通过曝光关联测试，或设备配置已改变。")
                self.control_report = report
            except Exception as error:
                self.log_message(str(error))
        self.source_label.setText("正在连接原版 BeamMic…")
        self.demo_group.hide()
        def connect():
            client = None
            def ensure_open():
                if self.closing:
                    raise RuntimeError("软件正在关闭，连接已取消")
            try:
                if old_source:
                    old_source.close()
                ensure_open()
                connection_profile = Path(profile)
                if selected_source is not None:
                    values = json.loads(connection_profile.read_text(encoding='utf-8-sig'))
                    values['sourceName'] = selected_source
                    connection_profile = self.camera_settings_path.parent / 'cache' / f'connection-{generation}.json'
                    connection_profile.parent.mkdir(parents=True, exist_ok=True)
                    connection_profile.write_text(json.dumps(values, ensure_ascii=False), encoding='utf-8')
                holder = []
                def receive(message):
                    if message.get("type") == "frame" and holder:
                        try:
                            frame = holder[0].read_frame(message["descriptor"])
                            if frame:
                                self.recorder.offer(frame)
                                self.enqueue_frame(generation, frame)
                        except Exception as error:
                            self.signals.bridge_event.emit((generation, {"type": "error", "message": str(error)}))
                    else:
                        self.signals.bridge_event.emit((generation, message))
                client = BridgeClient(Path(executable), connection_profile, receive)
                holder.append(client)
                deadline = time.monotonic() + 60
                while not client.capabilities and time.monotonic() < deadline and not self.closing:
                    if client.process.poll() is not None:
                        raise RuntimeError("桥接启动失败，请查看状态报告")
                    time.sleep(0.05)
                ensure_open()
                if not client.capabilities:
                    raise RuntimeError("接口能力检查超时")
                try:
                    client.synchronize_clock()
                except RuntimeError:
                    pass  # Older bridges retain explicitly labelled wall-clock timing.
                if "fixed_point_int32_v1" in client.capabilities.get("wire_encodings", []):
                    client.command("set_transport", encoding="fixed_point_int32_v1")
                # The new bridge already probes a stopped source before its
                # first capability report. Avoid repeating full-array discovery
                # on a preview connection; old/incomplete bridges still probe.
                startup_fields = ('minimum_us','maximum_us','step_us','current_exposure_setting_us','diagnostics')
                if (self.control_report is not None or not client.capabilities.get('source')
                        or not client.capabilities.get('exposure_control')
                        or any(client.capabilities.get(key) is None for key in startup_fields)):
                    client.command("probe")
                ensure_open()
                if preview_exposure_us is not None:
                    reply = client.command("set_preview_exposure", purpose="preview", exposure_us=preview_exposure_us)
                    self.signals.bridge_event.emit((generation, {"type": "log", "message":
                        f"预览曝光设置已回读：{reply['exposure_setting_us']:.3f} μs；逐帧曝光与量程仍未验证"}))
                if client.capabilities.get("camera_format", {}).get("configured"):
                    state = client.command("set_format", format=initial_format, _timeout=30)
                    self.signals.operation.emit({"kind": "initial_camera_format", "format": initial_format,
                                                 "state": state, "generation": generation})
                else:
                    self.signals.operation.emit({"kind": "camera_format_unavailable", "generation": generation})
                ensure_open()
                try:
                    client.command("start")
                except RuntimeError as error:
                    self.signals.bridge_event.emit((generation, {"type": "log", "message": str(error) + "；请在原版 BeamMic 选择相机后，点击开始采集／刷新预检。"}))
                ensure_open()
                client.set_rate(self.rate.current)
                if self.control_report is not None:
                    deadline = time.monotonic() + 2
                    while not client.capabilities.get("exposure_verified") and time.monotonic() < deadline and not self.closing:
                        time.sleep(.05)
                    ensure_open()
                    try:
                        client.command("probe")
                        ensure_open()
                        client.command("claim_exposure")
                    except RuntimeError as error:
                        self.signals.bridge_event.emit((generation, {"type": "log", "message": "曝光管理尚未就绪：" + str(error)}))
                ensure_open()
                self.signals.operation.emit({"kind": "connected", "source": client, "generation": generation})
            except Exception as error:
                if client:
                    client.close()
                self.signals.operation.emit({"kind": "error", "message": str(error), "generation": generation, "connection_error": True})
        self.pool.submit(connect)

    def apply_capabilities(self, capabilities):
        self.capabilities = capabilities
        controlled = capabilities.get("simulated") or (self.control_report is not None
                     and self.control_report.get("assembly_version") == capabilities.get("assembly_version")
                     and self.control_report.get("source") == capabilities.get("source"))
        self.capture_ready = bool(controlled and capabilities.get("exposure_verified") and capabilities.get("saturation_verified")
                                  and (capabilities.get("simulated") or (capabilities.get("exposure_control") and capabilities.get("exposure_owned"))))
        for attribute, key in [("minimum_us", "minimum_us"), ("maximum_us", "maximum_us"), ("step_us", "step_us")]:
            if key in capabilities:
                setattr(self.exposure, attribute, max(0.000001, float(capabilities[key])))
        self.exposure.set_preview_ceiling(capabilities.get("preview_maximum_setting_us"))
        self.log_message(json.dumps(capabilities, ensure_ascii=False))
        self.update_exposure_controls()

    def restart_real_capture(self):
        if not isinstance(self.source, BridgeClient) or self.restarting:
            return
        self.hotplug_suspended = False
        if self.pending_exposure or self.format_switching:
            self.log_message("相机控制尚未结束，请等待回读后再恢复采集")
            return
        self.restarting = True
        self.restart_button.setEnabled(False)
        source, generation = self.source, self.source_generation
        def restart():
            try:
                source.command("probe")
                source.command("start")
                if self.control_report is not None:
                    source.command("claim_exposure")
                self.signals.operation.emit({"kind": "capture_restarted", "generation": generation})
            except RuntimeError as error:
                self.signals.operation.emit({"kind": "error", "message": str(error), "generation": generation, "control_error": True})
        self.pool.submit(restart)

    def pause_real_capture(self):
        if not isinstance(self.source, BridgeClient):
            return
        self.hotplug_suspended = True
        source, generation = self.source, self.source_generation
        def pause():
            try:
                source.command("stop")
            except RuntimeError as error:
                self.signals.operation.emit({"kind": "error", "message": str(error), "generation": generation, "control_error": True})
        self.pool.submit(pause)

    def bridge_event(self, payload):
        generation, event = payload
        if generation != self.source_generation or self.closing:
            return
        kind = event.get("type")
        if kind == "capabilities":
            self.apply_capabilities(event["report"])
        elif kind == "error":
            self.exposure.invalidate(event.get("message", "相机错误"))
            self.capture = None
            self.capture_label.setText("测量已暂停：" + event.get("message", "相机错误"))
            self.log_message(event.get("message", "相机错误"))
            self.reset_interactive("相机数据错误，请重新测量")
        elif kind == "log":
            self.log_message(event.get("message", ""))
        elif kind == "control_state":
            self.camera_phase = event["phase"]
            self.control_history.append({"at": time.strftime("%H:%M:%S"), **event})
            self.last_control_generation = max(self.last_control_generation, int(event["generation"]))
            if event["phase"] == "transition":
                self.frames.clear()
                self.jobs.clear()
                self.invalidate_live_fit()
                if self.capture:
                    if event.get("reason") in ("set_exposure", "probe", "claim_exposure"):
                        self.capture.fits.clear()
                        self.capture.exposure_us = None
                        self.capture.reason = "控制切换，等待新条件下重新累计"
                    else:
                        self.capture.fits.clear()
                        self.capture.exposure_us = None
                        self.capture.reason = "采集暂停，恢复后重新累计当前批次"
                self.capture_ready = False
                self.last_stable_fit_ns = 0
                self.exposure.invalidate("采集控制切换，等待已验证的新数据")
                if self.last_fit_ns:
                    self.view.set_fit_freshness(False, (time.monotonic_ns() - self.last_fit_ns) / 1e9)
                self.recorder.note({"kind": "control_state", **event})
                if event.get("reason") != "probe":
                    self.recorder.stop()
        self.refresh_exposure_status()

    def operation(self, result):
        if self.closing:
            if result.get("kind") == "connected":
                result["source"].close()
            return
        if result.get("generation", self.source_generation) != self.source_generation:
            if result.get("kind") == "connected":
                result["source"].close()
            return
        kind = result["kind"]
        if kind == "connected":
            self.bridge_connecting = False
            self.hotplug_pending = False
            self.bridge_ready_at = time.monotonic()
            self.source = result["source"]
            self.set_preview_optimizations(self.preview_optimizations)
            self.apply_capabilities(self.source.capabilities)
            self.source_label.setText("BeamMic · " + str(self.source.capabilities.get("source", "相机")))
            self.preferred_camera = self.source.capabilities.get('source')
            self.pause_button.setEnabled(True)
            self.request_camera_format()
        elif kind in ("camera_format", "initial_camera_format"):
            self.format_supported = True
            self.applied_camera_format = result["format"]
            if "elapsed_ms" in result:
                self.camera_format_times_ms.append(result["elapsed_ms"])
            self.format_switching = False
            state = result["state"]
            self.camera_format_label.setText(("2×2 binning" if result["format"] == "binning" else "全幅1×1")
                                            + f" · {state['expected_width']}×{state['expected_height']} · 保留完整视野")
            self.request_camera_format()
        elif kind == "camera_format_unavailable":
            self.format_supported = False
            self.applied_camera_format = "unchanged"
            self.camera_format_label.setText("未配置已核对的2×2预设，保留当前相机格式")
            self.log_message("此设备的原生格式预设未配置，按当前格式预览；软件缩图不会作为硬件binning。")
        elif kind == "camera_format_error":
            self.format_switching = False
            self.applied_camera_format = None
            self.last_control_error = result["message"]
            self.camera_format_label.setText("格式切换失败：" + result["message"])
            self.log_message(result["message"])
        elif kind == "exposure":
            self.pending_exposure = False
            self.exposure.acknowledge(result["value"]["exposure_us"], result["value"]["epoch"])
        elif kind == "preview_exposure":
            self.pending_exposure = False
            value = result["value"]
            self.exposure.set_preview_ceiling(value.get("effective_maximum_us"))
            self.exposure.acknowledge_preview(value["exposure_setting_us"], value["exposure_epoch"], value["control_generation"])
            self.recorder.note({"kind": "preview_exposure", **value})
        elif kind == "exposure_canceled":
            self.pending_exposure = False
            self.exposure.pending_us = self.exposure.pending_epoch = None
            self.exposure.invalidate("自动曝光已关闭，等待当前曝光的有效帧")
        elif kind == "manual_exposure":
            self.pending_exposure = False
            report = result["report"]
            self.manual_exposure_history.append(report)
            value = report["value"]
            if value is not None:
                self.exposure.reset_scene()
                if result["preview"]:
                    self.exposure.set_preview_ceiling(value.get("effective_maximum_us"))
                    self.capabilities["current_exposure_setting_us"] = report["actual_us"]
                    self.exposure.acknowledge_preview(report["actual_us"], value["exposure_epoch"], value["control_generation"])
                else:
                    self.exposure.acknowledge(report["actual_us"], value["epoch"])
            if not report["changed"] and not self.exposure.enabled:
                self.exposure.invalidate("保持当前曝光：已到设备上限/下限或未发现下一可用档位")
            self.recorder.note({"kind": "manual_exposure", **report})
            self.log_message("手动曝光：" + format_exposure(report["actual_us"]) + f" · 请求 {len(report['attempts'])} 次")
        elif kind == "manual_exposure_error":
            self.pending_exposure = False
            self.last_control_error = result["message"]
            self.exposure.reject_request("手动曝光失败：" + result["message"])
            self.log_message(self.exposure.state.reason)
        elif kind == "capture_restarted":
            self.restarting = False
            self.restart_button.setEnabled(True)
            self.last_control_error = None
            self.camera_phase = "accepting"
            self.exposure.preview_error = None
            self.exposure.pending_us = self.exposure.pending_epoch = None
            self.exposure.reset_scene("采集已恢复，等待新帧和曝光稳定")
            self.log_message("已恢复采集，等待新控制代次的有效帧")
        elif kind == 'hotplug_scan':
            self.hotplug_pending = False
            self.hotplug_next_check = time.monotonic()+3
            if not self.hotplug_input.isChecked() or self.hotplug_suspended:
                return
            candidates = sorted({name for name in result.get('report', {}).get('available_sources', [])
                                 if name.casefold() not in ('beammaker', 'fileconsole')})
            if result.get('error'):
                self.source_label.setText('相机重连等待中：'+result['error'])
            elif not candidates:
                self.source_label.setText('未检测到CCD · 等待热插拔自动重连')
            else:
                selected = self.preferred_camera if self.preferred_camera in candidates else (candidates[0] if len(candidates) == 1 else None)
                if selected:
                    self.connect_bridge(*self.bridge_paths, selected_source=selected)
                else:
                    self.hotplug_camera_input.clear()
                    self.hotplug_camera_input.addItems(candidates)
                    self.hotplug_camera_input.show()
                    self.hotplug_connect_button.show()
                    self.source_label.setText('检测到多台CCD · 请在设置中选择并连接')
                    self.hotplug_suspended = True
        elif kind == "installed":
            self.installing = False
            self.reload_plugins()
            self.log_message("插件与共享环境安装完成：" + result["manifest"]["name"])
            if result.get("activate"):
                self.activate(result["manifest"]["id"])
        elif kind == "log":
            self.log_message(result["message"])
        elif kind == "diagnostic_status":
            state = result["state"]
            self.diagnostic_status.setText(f"{state['state']} · 已保存 {state['saved']}/{state.get('requested', 5)} 张 · "
                                           f"漏采 {state.get('dropped', 0)} · {state.get('reason', '')}\n{state.get('folder', '')}")
        elif kind == "status_report":
            try:
                report = result["report"]
                if "capabilities" in result:
                    report["capabilities"] = result["capabilities"]
                if result.get("probe_error"):
                    report["probe_error"] = result["probe_error"]
                Path(result["filename"]).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                self.log_message("状态与接口诊断报告已导出")
            except (OSError, ValueError, TypeError) as error:
                self.log_message("状态报告导出失败：" + str(error))
        elif kind == "error":
            if result.get('connection_error'):
                self.bridge_connecting = False
                self.hotplug_next_check = time.monotonic()+3
            control_error = result.get("control_error", self.pending_exposure or self.restarting)
            self.pending_exposure = False
            self.installing = False
            self.restarting = False
            self.restart_button.setEnabled(True)
            if control_error:
                self.last_control_error = result["message"]
                self.control_history.append({"at": time.strftime("%H:%M:%S"), "type": "command_error", "message": result["message"]})
            self.exposure.reject_request(result["message"])
            self.log_message(result["message"])
            self.capture_label.setText(result["message"])
        self.update_exposure_controls()
        self.refresh_exposure_status()

    def tick(self):
        if self.format_switching:
            return
        now = time.monotonic()
        # The bridge already limits callback acceptance to the requested FPS.
        # A second UI deadline can hold a ready frame for another whole period.
        if now < self.next_render and not isinstance(self.source, BridgeClient):
            return
        packet = self.frames.take()
        if packet is None:
            return
        generation, frame = packet
        if generation != self.source_generation:
            return
        if frame.metadata.get("control_generation", 0) < self.last_control_generation:
            return
        if self.last_frame and frame.frame_id <= self.last_frame.frame_id:
            return
        ui_started = time.perf_counter_ns()
        timing = {'frame_id': frame.frame_id, 'optimized': self.preview_optimizations,
                  'mailbox_wait_ms': (ui_started-frame.metadata.get('ui_mailbox_put_perf_ns', ui_started))/1e6}
        self.last_render = now
        self.next_render = max(self.next_render + 1 / self.rate.current, now + .001)
        if self.coordinate_key is not None and frame.coordinate_key != self.coordinate_key:
            self.recorder.stop()
            self.last_good_fit = None
            self.last_good_fit_ns = 0
            self.capture = None
            self.jobs.clear()
            self.last_fit = None
            self.view.current_fit = None
            self.view.overlays(None, [])
            self.reset_interactive("采集坐标发生变化，请重新测量")
            self.view.selection = None
            self.release_fixed_circle()
        self.coordinate_key = frame.coordinate_key
        self.last_frame = frame
        if frame.metadata.get("acquisition_format") in ("binning", "full"):
            self.camera_format_label.setText(("2×2 binning" if frame.metadata["acquisition_format"] == "binning" else "全幅1×1")
                                            + f" · {frame.shape[1]}×{frame.shape[0]} · 保留完整视野")
        if isinstance(frame, PreviewFrame):
            self.capture_ready = False
            self.capture = None
        if self.control_report is not None and not isinstance(frame, PreviewFrame):
            self.capture_ready = bool(self.capabilities.get("exposure_control") and self.capabilities.get("exposure_owned") and frame.exposure_verified
                                      and frame.saturation_verified
                                      and self.control_report.get("coordinate_key") == frame.coordinate_key)
        self.last_frame_ns = time.monotonic_ns()
        self.received_rate.add(frame.frame_id)
        image_started = time.perf_counter_ns()
        timing['state_prepare_ms'] = (image_started-ui_started)/1e6
        self.view.set_image(frame)
        self.update_display_status()
        overlay_started = time.perf_counter_ns()
        timing['image_prepare_ms'] = (overlay_started-image_started)/1e6
        if self.last_fit:
            reference_ns = self.last_good_fit_ns if not self.last_fit.valid and self.last_good_fit else self.last_fit_ns
            age = max(0, (time.monotonic_ns() - reference_ns) / 1e9)
            self.view.set_fit_freshness(False, age, failed=not self.last_fit.valid)
        self.jobs.put((frame, self.view.selection, generation, self.selection_generation, self.fit_settings))
        preview_control = bool(isinstance(frame, PreviewFrame) and isinstance(self.source, BridgeClient)
                               and self.capabilities.get("exposure_control"))
        exposure_started = time.perf_counter()
        timing['overlay_jobs_ms'] = (time.perf_counter_ns()-overlay_started)/1e6
        if self.pending_exposure:
            # A manual write may still be in flight when auto is re-enabled.
            # Do not create an unsubmitted auto request while that worker owns
            # the camera; its final readback/epoch must be acknowledged first.
            request = None
        elif preview_control:
            request = self.exposure.inspect_preview(frame)
        else:
            request = self.exposure.inspect(frame) if self.source and self.capture_ready else None
        timing['exposure_check_ms'] = (time.perf_counter()-exposure_started)*1000
        self.exposure_times_ms.append(timing['exposure_check_ms'])
        if not self.capture_ready and not preview_control:
            self.exposure.invalidate("仅预览：需通过当前配置的曝光预检")
        if request is not None and self.source and not self.pending_exposure and (self.capture_ready or preview_control):
            self.pending_exposure = True
            source = self.source
            def set_exposure():
                try:
                    if not self.exposure.enabled or generation != self.source_generation:
                        self.signals.operation.emit({"kind": "exposure_canceled", "generation": generation})
                        return
                    if preview_control:
                        value = source.command("set_preview_exposure", purpose="preview", exposure_us=request)
                    else:
                        value = source.set_exposure(request)
                    self.signals.operation.emit({"kind": "preview_exposure" if preview_control else "exposure", "value": value, "generation": generation})
                except Exception as error:
                    self.signals.operation.emit({"kind": "error", "message": str(error), "generation": generation, "control_error": True})
            self.pool.submit(set_exposure)
        if isinstance(frame, PreviewFrame):
            self.capture_label.setText("已读取数值图像；定位圈仅供预览，曝光与量程验证后开放测量")
        self.refresh_exposure_status()
        self.update_exposure_controls()
        self.refresh_radius_readout()
        timing['tick_finished_perf_ns'] = time.perf_counter_ns()
        timing['tick_ms'] = (timing['tick_finished_perf_ns']-ui_started)/1e6
        timing['status_control_ms'] = max(0., timing['tick_ms']-sum(timing[k] for k in (
            'state_prepare_ms', 'image_prepare_ms', 'overlay_jobs_ms', 'exposure_check_ms')))
        self.ui_frame_timings.append(timing)

    def painted(self, identity):
        if self.last_frame and identity == self.last_frame.frame_id:
            if self.ui_frame_timings and self.ui_frame_timings[-1]['frame_id'] == identity:
                timing = self.ui_frame_timings[-1]
                timing['post_tick_to_paint_ms'] = (time.perf_counter_ns()-timing['tick_finished_perf_ns'])/1e6
                timing['mailbox_to_paint_ms'] = timing['mailbox_wait_ms']+timing['tick_ms']+timing['post_tick_to_paint_ms']
            self.display_rate.add(identity)
            host_latency = (time.monotonic_ns() - self.last_frame.received_ns) / 1e6
            received_perf = self.last_frame.metadata.get("transport_received_perf_ns")
            if received_perf is not None:
                host_latency = (time.perf_counter_ns() - received_perf) / 1e6
            self.latencies.append(host_latency)
            callback_latency = self.last_frame.metadata.get("callback_to_host_receive_ms")
            if callback_latency is not None:
                self.callback_display_latencies.append(callback_latency + host_latency)

    def fit_result(self, result):
        frame, fit, generation, selection_generation, elapsed = result[:5]
        if generation != self.source_generation or selection_generation != self.selection_generation or self.closing:
            return
        if self.last_frame and frame.coordinate_key != self.last_frame.coordinate_key:
            return
        if self.last_frame and isinstance(frame, PreviewFrame) != isinstance(self.last_frame, PreviewFrame):
            return
        if frame.metadata.get("control_generation", 0) < self.last_control_generation:
            return
        if self.pending_exposure or self.exposure.pending_us is not None:
            return
        if self.last_frame and frame.exposure_epoch != self.last_frame.exposure_epoch:
            return
        if self.last_fit and fit.frame_id <= self.last_fit.frame_id:
            return
        self.last_fit, self.last_fit_ns = fit, frame.received_ns
        self.last_fit_frame = frame
        self.fit_times_ms.append(elapsed * 1000)
        if len(result) > 5:
            self.localization_diagnostics.append({"frame_id": frame.frame_id, **result[5]})
        self.recorder.note({"kind": "fit", "frame_id": frame.frame_id, "fit": fit.to_dict(), "fit_ms": elapsed * 1000,
                            "localization": result[5] if len(result) > 5 else None})
        self.processed_rate.add(frame.frame_id)
        stable = (self.capture_ready and self.exposure.state.stable and self.exposure.state.mode == "measurement"
                  and frame.exposure_epoch == self.exposure.state.epoch
                  and self.exposure.last_exposure is not None
                  and np.isclose(frame.exposure_us, self.exposure.last_exposure, rtol=.005)
                  and self.last_frame and frame.coordinate_key == self.last_frame.coordinate_key
                  and time.monotonic_ns() - frame.received_ns <= 2_000_000_000)
        if fit.valid and stable:
            self.fit_rate.add(frame.frame_id)
        self.last_stable_fit_ns = frame.received_ns if fit.valid and stable else 0
        self.view.overlays(fit, [shape for shapes in self.overlays.values() for shape in shapes])
        if fit.valid:
            self.last_good_fit, self.last_good_fit_ns = fit, frame.received_ns
        elif self.last_good_fit and time.monotonic_ns() - self.last_good_fit_ns <= 2_000_000_000:
            self.view.overlays(self.last_good_fit, [shape for shapes in self.overlays.values() for shape in shapes])
        is_current = bool(fit.valid and self.last_frame and frame.frame_id == self.last_frame.frame_id)
        age_ns = frame.received_ns if fit.valid or not self.last_good_fit else self.last_good_fit_ns
        self.view.set_fit_freshness(is_current, max(0, (time.monotonic_ns() - age_ns) / 1e9), failed=not fit.valid)
        self.update_circle_button()
        if self.last_frame and frame.frame_id == self.last_frame.frame_id:
            self.view.set_image(frame, fit)
        self.refresh_radius_readout()
        if self.capture:
            try:
                measurement = self.capture.add(frame, fit, stable)
                self.capture_label.setText(self.capture.reason)
                if self.capture_owner in self.plugin_panels:
                    self.plugin_panels[self.capture_owner].note.setText(self.capture.reason)
                if measurement:
                    owner = self.plugins.get(self.capture_owner)
                    if owner:
                        owner.send({"type": "measurement", "measurement": measurement.to_dict()})
                    self.capture_label.setText(f"已记录 {measurement.sample_count} 帧；中心抖动 {measurement.center_std_px:.3f} px")
                    if self.capture_owner in self.plugin_panels:
                        self.plugin_panels[self.capture_owner].note.setText(self.capture_label.text())
                    self.capture = None
            except Exception as error:
                self.capture = None
                self.capture_label.setText(str(error))
                self.reset_interactive(str(error))
        # A completed fit belongs to its own numeric frame even if preview advanced.
        # Never substitute last_good_fit here: that is a display-only reference.
        if self.plugins and not isinstance(frame, PreviewFrame):
            descriptor = self.publisher.publish(frame)
            descriptor["frame"]["metadata"] = {**frame.metadata, "measurement_stable": bool(stable), "quantitative_ready": self.capture_ready,
                                                "matches_display_frame": is_current,
                                                "fit_age_ms": max(0, (time.monotonic_ns() - frame.received_ns) / 1e6),
                                                "selection": self.view.selection,
                                                "auto_exposure": self.exposure.enabled}
            for plugin in list(self.plugins.values()):
                if plugin.alive:
                    plugin.publish(descriptor, fit)

    def update_status(self):
        self.poll_hotplug()
        self.update_exposure_controls()
        self.refresh_exposure_status()
        self.refresh_radius_readout()
        latency = float(np.percentile(self.latencies, 95)) if self.latencies else 0
        label = "预览快照（来源未验证）" if isinstance(self.last_frame, PreviewFrame) else "测量快照"
        self.metrics_label.setText(f"{label} {self.received_rate.fps:.1f} FPS · 定位 {self.processed_rate.fps:.2f} Hz · 有效拟合 {self.fit_rate.fps:.1f} FPS · "
                                  f"显示 {self.display_rate.fps:.1f} FPS · 收帧→显示 P95 {latency:.1f} ms · 当前目标 {self.rate.current:g}")
        if self.callback_display_latencies:
            self.metrics_label.setText(self.metrics_label.text() + f" · SDK回调→显示估计 P95 {np.percentile(self.callback_display_latencies, 95):.1f} ms")
        self.detail_metrics.setText(self.metrics_label.text())
        self.metrics_label.setText(f"{label} · 显示 {self.display_rate.fps:.1f} FPS · 定位 {self.processed_rate.fps:.2f} Hz · 收帧→显示 P95 {latency:.1f} ms")
        # Fitting has its own latest-frame mailbox; slow analysis must not throttle preview.
        render_latency = float(np.percentile(self.view.render_times_ms, 95)) if self.view.render_times_ms else 0
        observed = (self.rate.current if self.preview_priority_input.isChecked() and render_latency <= 200
                    else self.received_rate.fps)
        lowered = self.rate.observe(observed, render_latency)
        if lowered is not None:
            self.log_message(f"吞吐或延迟不稳定，目标速率自动降低到 {lowered:g} FPS")
            if self.source:
                source = self.source
                self.pool.submit(source.set_rate, lowered)
        if self.last_frame_ns and time.monotonic_ns() - self.last_frame_ns > 2_000_000_000:
            if self.exposure.state.reason != "超过2秒没有新帧":
                self.exposure.invalidate("超过2秒没有新帧")
                self.capture = None
                detail = self.last_control_error or ("采集已暂停，可点击开始采集／刷新预检恢复" if self.camera_phase == "paused" else "没有新帧，请检查相机与遮光。")
                self.capture_label.setText("测量暂停：" + detail)
                self.reset_interactive("没有新帧，请重新测量")
            self.metrics_label.setText(self.metrics_label.text() + f" · 已{(time.monotonic_ns()-self.last_frame_ns)/1e9:.1f} s无新帧")
        if self.last_fit_ns:
            reference_ns = self.last_good_fit_ns if self.last_fit and not self.last_fit.valid and self.last_good_fit else self.last_fit_ns
            age = max(0, (time.monotonic_ns() - reference_ns) / 1e9)
            current = bool(self.last_fit and self.last_fit.valid and self.last_frame and self.last_fit.frame_id == self.last_frame.frame_id
                           and self.last_frame.metadata.get("control_generation", 0) >= self.last_control_generation)
            self.view.set_fit_freshness(current, age, failed=bool(self.last_fit and not self.last_fit.valid))
            if age > 2:
                self.view.overlays(None, [shape for shapes in self.overlays.values() for shape in shapes])
            self.update_circle_button()
        self.refresh_plugin_readiness()

    def update_circle_button(self):
        fixed = self.view.fixed_fit is not None
        self.fixed_options.setVisible(fixed)
        for checkbox, value in ((self.track_center_input, self.view.track_center),
                                (self.connect_centers_input, self.view.connect_centers),
                                (self.movable_circle_input, self.view.fixed_editable)):
            checkbox.blockSignals(True)
            checkbox.setChecked(value)
            checkbox.blockSignals(False)
        if fixed:
            self.circle_note.setText("紫色＋：参考圈中心；白色×：最新定位；非同帧以虚线和帧龄标明，失败或超2 s隐藏。\n"
                                     + ("拖动圈内移动；边缘拖动或滚轮缩放。Ctrl+滚轮缩放画面。"
                                        if self.view.fixed_editable else "勾选可移动圈后可拖动、缩放；参考圈不作为测量结果。"))
        else:
            if self.fit_settings.algorithm == 'laserbeamsize':
                self.circle_note.setText("光圈表示D4σ二阶矩椭圆，十字表示强度质心；仅高斯光斑时等效于1/e²边界。\n"
                                         "饱和状态以提示为准；实际定位和测量持续更新。")
            else:
                self.circle_note.setText("拟合圈标出所选相对强度的边界及中心，颜色不代替拟合边界。\n"
                                         "圈默认标出中心；实际定位和测量持续更新。")
        self.fixed_circle_button.setText("光圈已固定" if fixed else "光圈已跟随")
        self.fixed_circle_button.setEnabled(self.auto_circle.isChecked() and
                                            (fixed or bool(self.view.current_fit and self.view.current_fit.valid
                                                           and self.view.fit_age_s <= 2 and not self.view.fit_failed)))

    def change_auto_circle(self, enabled):
        self.view.set_auto_circle(enabled)
        self.update_circle_button()

    def toggle_fixed_circle(self):
        self.view.toggle_fixed_circle()
        self.update_circle_button()

    def change_fixed_display(self, *_):
        self.view.set_fixed_display(self.track_center_input.isChecked(), self.connect_centers_input.isChecked())

    def change_movable_circle(self, enabled):
        if enabled:
            self.select_button.setChecked(False)
        self.view.set_fixed_editable(enabled)
        self.update_circle_button()

    def release_fixed_circle(self):
        self.view.clear_fixed_circle()
        self.update_circle_button()

    def exact_boundary(self):
        self.fit_settings = replace(self.fit_settings, boundary_fraction=math.exp(-2))
        self.boundary_input.blockSignals(True)
        self.boundary_input.setValue(self.fit_settings.boundary_fraction * 100)
        self.boundary_input.blockSignals(False)
        self.change_fit_settings()

    def change_fit_settings(self, *_):
        # Changing the center or sampling policy must not round an exact e^-2
        # threshold through the spinbox's display precision.
        fraction = self.boundary_input.value() / 100 if self.sender() is self.boundary_input else self.fit_settings.boundary_fraction
        self.fit_settings = replace(self.fit_settings, algorithm=self.algorithm_input.currentData(), boundary_fraction=fraction,
                                   center_mode="boundary" if self.center_input.currentIndex() == 0 else "area",
                                   adaptive_enabled=self.adaptive_input.isChecked(),
                                   sampling_margin=self.sampling_margin_input.value() / 100,
                                   sampling_hysteresis=self.sampling_hysteresis_input.value() / 100)
        self.update_algorithm_controls()
        self.selection_generation += 1
        self.jobs.clear()
        self.last_fit = None
        self.last_good_fit = None
        self.last_good_fit_ns = self.last_stable_fit_ns = 0
        self.capture = None
        self.view.current_fit = None
        self.view.overlays(None, [])
        self.release_fixed_circle()
        if self.interactive != "waist":
            self.reset_interactive("定位定义已改变，近远红蓝中心均需重新记录")
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps(vars(self.fit_settings)), encoding="utf-8")
        self.capture_label.setText("定位定义已改变，请重新测量；设置已保存。")

    def update_algorithm_controls(self):
        geometric = self.fit_settings.algorithm == 'geometry'
        for widget in (self.center_input, self.boundary_input, self.exact_boundary_button,
                       self.adaptive_input, self.sampling_hysteresis_input):
            widget.setEnabled(geometric)

    def update_display_status(self):
        levels = self.view.display_levels
        text = levels.note if levels is not None else (
            "固定量程 · 达到饱和参考显示白色；等待图像。" if self.display_settings.mode == "fixed"
            else "自动拉伸 · 白色=当前显示峰值；等待图像。")
        if self.display_note.text() != text:
            self.display_note.setText(text)

    def update_radius_controls(self):
        enabled = self.radius_settings.mode == "lg"
        self.lg_order_input.setEnabled(enabled)
        self.lg_radial_input.setEnabled(enabled)

    def change_radius_settings(self, *_):
        self.radius_settings = RadiusSettings(
            self.radius_mode_input.currentData(), self.lg_order_input.value(), self.lg_radial_input.value(),
            self.pixel_preset_input.currentData(), self.radius_magnification_input.value())
        self.update_radius_controls()
        self.refresh_radius_readout()
        try:
            self.radius_settings.save(self.radius_settings_path)
        except OSError as error:
            self.log_message("半径显示设置保存失败：" + str(error))

    def refresh_radius_readout(self):
        frame, fit = self.last_fit_frame, self.last_fit
        current = self.last_frame
        if frame is None or fit is None:
            result = RadiusReadout()
        elif self.pending_exposure or self.exposure.pending_us is not None:
            result = RadiusReadout(reason="曝光切换中，等待新定位")
        elif (current is None or frame.coordinate_key != current.coordinate_key
              or frame.exposure_epoch != current.exposure_epoch
              or frame.metadata.get("control_generation", 0) < self.last_control_generation):
            result = RadiusReadout(reason="采集条件已改变，等待新定位")
        elif time.monotonic_ns() - frame.received_ns > 2_000_000_000:
            result = RadiusReadout(reason="定位已超过2秒，等待新定位")
        else:
            result = radius_readout(frame, fit, self.radius_settings, self.capabilities.get("source", ""))
        self.radius_readout = result
        self.fit_label.setText(radius_text(result, self.radius_settings))

    def change_display_mode(self, *_):
        self.display_settings = DisplaySettings(self.display_mode_input.currentData())
        self.view.set_display_mode(self.display_settings.mode)
        self.update_display_status()
        try:
            self.display_settings.save(self.display_settings_path)
        except OSError as error:
            self.log_message("显色设置保存失败：" + str(error))

    def change_rate(self, value):
        self.rate.configure(value)
        self.next_render = 0
        if self.source:
            self.pool.submit(self.source.set_rate, value)

    def change_localization_interval(self, value):
        self.localization_interval_s = float(value)
        self.processed_rate = RateMeter(max(10., 3 * self.localization_interval_s))
        self.last_analysis_started = -float('inf')
        self.analysis_starts.clear()
        self.jobs.clear()
        if self.capture:
            self.capture.fits.clear()
            self.capture_label.setText("定位间隔已改变，正式记录重新累计有效定位样本")

    def change_mode(self, index):
        if index == 1 and self.interactive:
            self.mode.blockSignals(True)
            self.mode.setCurrentIndex(0)
            self.mode.blockSignals(False)
            self.log_message("交互测量期间使用未饱和测量模式。")
            return
        self.exposure.set_mode("finding" if index else "measurement")
        self.capture = None
        self.request_camera_format()

    def change_auto_exposure(self, enabled):
        self.exposure.set_enabled(enabled)
        if self.capture:
            self.capture.fits.clear()
        self.capture_label.setText("曝光策略已切换，等待有效的新帧；当前记录将重新累计。")
        self.update_exposure_controls()

    def current_exposure_us(self):
        if self.exposure.pending_us is not None and not self.pending_exposure:
            return self.exposure.pending_us
        if isinstance(self.last_frame, PreviewFrame):
            return self.last_frame.metadata.get("exposure_setting_us")
        if self.last_frame is not None:
            return self.last_frame.exposure_us
        return self.capabilities.get("current_exposure_setting_us")

    def manual_exposure_available(self):
        return bool(self.source and not self.closing and not self.exposure.enabled
                    and (self.capabilities.get("simulated") or self.capabilities.get("exposure_control"))
                    and not self.format_switching and not self.pending_exposure
                    and self.exposure.pending_us is None and self.current_exposure_us() is not None
                    and self.last_frame_ns and time.monotonic_ns() - self.last_frame_ns < 2_000_000_000)

    def update_exposure_controls(self):
        self.exposure_value_label.setText(format_exposure(self.current_exposure_us()))
        available = self.manual_exposure_available()
        self.exposure_down_button.setEnabled(available)
        self.exposure_up_button.setEnabled(available)

    def refresh_exposure_status(self):
        # Status must advance even when the SDK has stopped producing frames.
        if self.last_control_error:
            reason = "控制失败：" + self.last_control_error + "；请点击开始采集／刷新预检恢复"
        else:
            reason = self.exposure.state.reason
        if self.camera_phase == "paused":
            reason = "采集已暂停 · " + reason
        elif self.camera_phase == "transition":
            reason = "相机控制中 · " + reason
        prefix = "设置回读 · 逐帧曝光未知 · 仅预览 · " if isinstance(self.last_frame, PreviewFrame) else ""
        self.exposure_label.setText(prefix + reason)

    def eventFilter(self, watched, event):
        if (event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and not event.modifiers() and isinstance(watched, QWidget) and watched.window() is self):
            space = event.key() == Qt.Key.Key_Space
            exposure_key = (event.type() == QEvent.Type.KeyPress
                            and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not self.exposure.enabled)
            if not (space or exposure_key):
                return super().eventFilter(watched, event)
            focus = QApplication.focusWidget() or watched
            while focus is not None and focus is not self:
                if isinstance(focus, (QAbstractSpinBox, QLineEdit, QComboBox, QAbstractItemView, QPlainTextEdit, QTextEdit)):
                    return super().eventFilter(watched, event)
                focus = focus.parentWidget()
            if space:
                # Consume release as well, so a focused button or checkbox does
                # not also activate. Holding Space must not flip the state back.
                if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
                    self.update_circle_button()
                    if self.fixed_circle_button.isEnabled():
                        self.toggle_fixed_circle()
                return True
            self.adjust_exposure(1 if event.key() == Qt.Key.Key_Up else -1)
            return True
        return super().eventFilter(watched, event)

    def adjust_exposure(self, direction):
        if not self.manual_exposure_available():
            return
        source, generation = self.source, self.source_generation
        current = self.current_exposure_us()
        minimum, maximum = self.exposure.minimum_us, self.exposure.maximum_us
        preview = isinstance(self.last_frame, PreviewFrame)
        self.pending_exposure = True
        self.invalidate_live_fit()
        self.exposure.invalidate("手动调整曝光，等待相机回读和新帧")
        if self.capture:
            self.capture.fits.clear()
            self.capture.exposure_us = None
        self.update_exposure_controls()
        def adjust():
            try:
                def setter(requested):
                    if preview:
                        return source.command("set_preview_exposure", purpose="preview", exposure_us=requested)
                    return source.set_exposure(requested)
                report = adjust_manual_exposure(current, direction, minimum, maximum, setter,
                    canceled=lambda: self.closing or self.exposure.enabled or generation != self.source_generation)
                self.signals.operation.emit({"kind": "manual_exposure", "report": report,
                                             "preview": preview, "generation": generation})
            except Exception as error:
                self.signals.operation.emit({"kind": "manual_exposure_error", "message": str(error), "generation": generation})
        self.pool.submit(adjust)

    def invalidate_live_fit(self):
        self.jobs.clear()
        self.last_fit = self.last_good_fit = None
        self.last_fit_frame = None
        self.last_fit_ns = self.last_good_fit_ns = self.last_stable_fit_ns = 0
        self.view.overlays(None, [shape for shapes in self.overlays.values() for shape in shapes])
        self.view.set_fit_freshness(False, 3)
        self.refresh_radius_readout()

    def measurement_mode(self):
        self.mode.blockSignals(True)
        self.mode.setCurrentIndex(0)
        self.mode.blockSignals(False)
        if self.exposure.state.mode != "measurement":
            self.exposure.set_mode("measurement")
        self.request_camera_format()

    def desired_camera_format(self):
        return self.camera_settings.format_for_mode(self.mode.currentIndex() == 0)

    def change_camera_settings(self, enabled):
        self.camera_settings = replace(self.camera_settings, measurement_full_frame=bool(enabled))
        try:
            self.camera_settings.save(self.camera_settings_path)
        except OSError as error:
            self.log_message("采集设置保存失败：" + str(error))
        if not isinstance(self.source, BridgeClient):
            self.camera_format_label.setText("测量模式使用全幅 · 实机连接后生效" if enabled else "默认2×2 binning · 保留完整视野")
        self.request_camera_format()

    def change_hotplug(self, enabled):
        self.camera_settings = replace(self.camera_settings, hotplug_enabled=bool(enabled))
        try:
            self.camera_settings.save(self.camera_settings_path)
        except OSError as error:
            self.log_message('热插拔设置保存失败：'+str(error))
        if enabled:
            self.hotplug_suspended = False
        self.hotplug_next_check = 0.

    def connect_detected_camera(self):
        selected = self.hotplug_camera_input.currentText()
        if selected and self.bridge_paths and not self.bridge_connecting:
            self.connect_bridge(*self.bridge_paths, selected_source=selected)

    def poll_hotplug(self):
        if (self.closing or not self.bridge_paths or not self.hotplug_input.isChecked()
                or self.hotplug_suspended or self.hotplug_pending or self.bridge_connecting
                or self.pending_exposure or self.format_switching):
            return
        now = time.monotonic()
        if now < self.hotplug_next_check:
            return
        if self.source is not None:
            alive = self.source.process.poll() is None
            if alive and ((self.last_frame_ns and time.monotonic_ns()-self.last_frame_ns < 3_000_000_000)
                          or (not self.last_frame_ns and now-self.bridge_ready_at < 15)):
                return
        old_source, self.source = self.source, None
        self.hotplug_pending = True
        generation = self.begin_source()
        self.source_label.setText('相机数据中断 · 正在后台检测并重连')
        self.view.selection = None
        self.view.overlays(None, [])
        self.reset_interactive('相机连接改变，旧测量已清空；请重新测量')
        executable, profile = self.bridge_paths
        def discover():
            result = {'kind':'hotplug_scan', 'generation':generation}
            try:
                if old_source:
                    old_source.close()
                if not self.closing:
                    result['report'] = BridgeClient.discover(executable, profile)
            except Exception as error:
                result['error'] = str(error)
            self.signals.operation.emit(result)
        self.pool.submit(discover)

    def request_camera_format(self):
        if not isinstance(self.source, BridgeClient) or self.closing or self.format_switching or self.format_supported is False:
            return
        target = self.desired_camera_format()
        if target == self.applied_camera_format:
            return
        self.format_switching = True
        self.exposure.reset_scene('采集格式改变，重新稳定曝光')
        self.frames.clear()
        self.jobs.clear()
        self.selection_generation += 1
        self.view.selection = None
        self.last_fit = self.last_good_fit = None
        self.last_fit_ns = self.last_good_fit_ns = self.last_stable_fit_ns = 0
        self.view.overlays(None, [])
        self.release_fixed_circle()
        self.reset_interactive("相机格式改变，旧框选及测量已清空，请重新测量")
        self.capture_ready = False
        self.camera_format_label.setText("正在切换相机格式，等待新尺寸图像…")
        source, generation = self.source, self.source_generation
        def switch():
            started = time.monotonic()
            try:
                state = source.command("set_format", format=target, _timeout=30)
                self.signals.operation.emit({"kind": "camera_format", "format": target, "state": state,
                                             "elapsed_ms": (time.monotonic() - started) * 1000, "generation": generation})
            except Exception as error:
                self.signals.operation.emit({"kind": "camera_format_error", "message": str(error), "generation": generation})
        self.pool.submit(switch)

    def select_roi(self, selection):
        self.release_fixed_circle()
        self.selection_generation += 1
        self.invalidate_live_fit()
        self.exposure.reset_scene("主光斑选择已改变")
        self.capture = None
        self.jobs.clear()
        if self.interactive and self.interactive in self.plugins:
            self.plugins[self.interactive].send({"type": "action", "action": "selection_changed", "values": {}})
        self.overlays.clear()

    def clear_selection(self):
        self.view.selection = None
        self.select_roi(None)

    def sim_selection(self):
        if isinstance(self.source, Simulator):
            self.source.plane = "near" if self.demo_plane.currentIndex() == 0 else "far"
            self.source.color = "red" if self.demo_color.currentIndex() == 0 else "blue"
            self.exposure.reset_scene("切换光束，等待曝光稳定")

    def sim_move(self, dx, dy):
        if isinstance(self.source, Simulator):
            self.source.move("near" if self.demo_mirror.currentIndex() == 0 else "far", dx, dy)

    def reload_plugins(self):
        self.catalog = {}
        for path in (self.assets / "plugins").glob("*/manifest.json"):
            manifest = PluginStore.validate_manifest(json.loads(path.read_text(encoding="utf-8")))
            self.catalog[manifest["id"]] = {"manifest": manifest, "directory": path.parent, "builtin": True}
        for identity, item in self.store.read()["plugins"].items():
            if item["manifest"].get("sdk_version") != 2:
                continue
            bundled = self.catalog.get(identity)
            if bundled:
                try:
                    if Version(bundled["manifest"]["version"]) > Version(item["manifest"]["version"]):
                        continue
                except InvalidVersion:
                    self.log_message(f"插件 {identity} 版本格式无效，使用内置版本。")
                    continue
            self.catalog[identity] = {"manifest": item["manifest"], "directory": self.store.root / item["path"], "builtin": False}
        selected = self.plugin_list.currentItem().data(Qt.ItemDataRole.UserRole) if self.plugin_list.currentItem() else None
        self.plugin_list.clear()
        for identity, item in self.catalog.items():
            entry = QListWidgetItem(item["manifest"]["name"] + (" · 运行中" if identity in self.plugins else ""))
            entry.setData(Qt.ItemDataRole.UserRole, identity)
            self.plugin_list.addItem(entry)
            if selected == identity:
                self.plugin_list.setCurrentItem(entry)

    def select_plugin(self, item, previous=None):
        if item:
            identity = item.data(Qt.ItemDataRole.UserRole)
            event = self.plugin_states.get(identity)
            self.plugin_detail.setText(event.get("text", "等待插件结果") if event else "启用后显示插件结果。")

    def enable_selected(self):
        item = self.plugin_list.currentItem()
        if item:
            self.activate(item.data(Qt.ItemDataRole.UserRole))

    def activate(self, identity):
        if identity in self.plugins:
            return True
        if self.installing:
            self.log_message("正在更新共享环境，请稍后启用插件。")
            return False
        item = self.catalog[identity]
        if item["manifest"].get("kind") == "interactive" and self.interactive:
            self.log_message("已有引导任务运行，请先停用该任务。")
            return False
        if identity in self.plugin_panels and isinstance(self.source, Simulator):
            self.source.waist_mode = identity == "waist"
            self.source.level_mode = identity in ("level", "collimation")
            self.source.double_height_mode = identity == "double_height"
            self.double_height_demo.setVisible(identity == "double_height")
            self.level_demo.setVisible(identity in ("level", "collimation"))
            if identity in ("level", "collimation"):
                self.plugin_panels[identity].widget().layout().insertWidget(4, self.level_demo)
                self.level_demo.show()
            self.exposure.invalidate("切换模拟测量光路，等待新帧")
        try:
            if (self.store.read()["environment"] and self.store.read().get("sdk_version") == 2
                    and (identity not in self.plugin_panels or self.store.read().get("sdk_package_version") == "2.1.0")):
                python, sdk_path = self.store.current_python(), None
            elif self.development and not self.store.read()["environment"]:
                python, sdk_path = Path(sys.executable), self.assets / "sdk" / "src"
            else:
                package = self.store.root / (identity + "-builtin.zip")
                with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as archive:
                    for path in item["directory"].rglob("*"):
                        if path.is_file() and "__pycache__" not in path.parts:
                            archive.write(path, path.relative_to(item["directory"]))
                self.install_package(package, activate=True)
                return False
            plugin = PluginProcess(python, item["directory"], item["manifest"], self.signals.plugin_event.emit, sdk_path)
            self.plugins[identity] = plugin
            if item["manifest"].get("kind") == "interactive":
                self.interactive = identity
                if identity not in self.plugin_panels:
                    self.measurement_mode()
            self.reload_plugins()
            if identity in self.plugin_panels:
                self.tabs.setCurrentWidget(self.plugin_panels[identity])
            self.refresh_plugin_readiness()
            return True
        except Exception as error:
            self.log_message(str(error))
            return False

    def stop_plugin(self, identity):
        plugin = self.plugins.pop(identity, None)
        if plugin:
            plugin.close()
        self.overlays.pop(identity, None)
        if self.interactive == identity:
            self.interactive = None
            self.capture = None
            self.capture_owner = None
            self.guidance_text.setText("交互测量插件已停用。")
            self.set_actions([])
        if identity in self.plugin_panels:
            panel = self.plugin_panels[identity]
            panel.set_event({"title": panel.default_title+"已停用", "text": "测量数据已释放；重新启用后从设置开始。",
                             "actions": [{"id": "activate", "label": "启用"+panel.default_title+"插件"}]})
            panel.set_measurement_status("")
            if isinstance(self.source, Simulator):
                self.source.waist_mode = False
                self.source.level_mode = False
                self.source.double_height_mode = False
            self.level_demo.hide()
            self.double_height_demo.hide()
        self.reload_plugins()

    def disable_selected(self):
        item = self.plugin_list.currentItem()
        if item:
            self.stop_plugin(item.data(Qt.ItemDataRole.UserRole))

    def uninstall_selected(self):
        item = self.plugin_list.currentItem()
        if not item or self.installing:
            return
        identity = item.data(Qt.ItemDataRole.UserRole)
        self.stop_plugin(identity)
        try:
            self.store.uninstall(identity)
            self.reload_plugins()
        except Exception as error:
            self.log_message(str(error))

    def import_package(self):
        package, _ = QFileDialog.getOpenFileName(self, "导入插件包", "", "插件包 (*.zip)")
        if package:
            self.install_package(Path(package))

    def install_package(self, package, activate=False):
        if self.installing:
            return
        for identity in list(self.plugins):
            self.stop_plugin(identity)
        self.installing = True
        self.log_message("正在构建候选共享环境；通过依赖和入口验证后切换。")
        def install():
            try:
                manifest = self.store.install(package, lambda text: self.signals.operation.emit({"kind": "log", "message": text}))
                self.signals.operation.emit({"kind": "installed", "manifest": manifest, "activate": activate})
            except Exception as error:
                self.signals.operation.emit({"kind": "error", "message": str(error)})
        self.pool.submit(install)

    def start_alignment(self):
        if not self.source or not self.capture_ready or self.last_frame is None:
            self.log_message("需要先连接并核对读帧、曝光控制、曝光关联和饱和量程，才能开始测量。")
            return
        values = {key: spin.value() for key, spin in self.geometry_inputs.items()}
        try:
            geometry = Geometry(**values)
            if isinstance(self.source, Simulator):
                self.source.geometry = geometry
            if not self.activate("alignment"):
                return
            self.measurement_mode()
            self.plugins["alignment"].send({"type": "action", "action": "configure", "values": values})
            self.tabs.setCurrentIndex(0)
        except Exception as error:
            self.log_message(str(error))

    def set_actions(self, actions):
        while self.action_layout.count():
            widget = self.action_layout.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        for action in actions:
            button = QPushButton(str(action.get("label", action["id"])))
            button.clicked.connect(lambda checked=False, identity=action["id"]: self.send_action(identity))
            self.action_layout.addWidget(button)

    def send_action(self, action):
        if self.interactive and self.interactive in self.plugins:
            if not self.allow_guidance_action(action):
                return
            if action == "reset":
                self.capture = None
            try:
                self.plugins[self.interactive].send({"type": "action", "action": action, "values": {}})
            except RuntimeError as error:
                self.log_message(str(error))

    def waist_action(self, action, values):
        self.panel_action("waist", action, values)

    def measurement_blockers(self):
        """Explain the existing quantitative contract without promoting preview data."""
        if not self.source:
            return ["未连接相机或模拟光路"]
        reasons = []
        frame = self.last_frame
        if frame is None:
            reasons.append("尚未收到当前相机的新图像")
        elif not self.last_frame_ns or time.monotonic_ns() - self.last_frame_ns > 2_000_000_000:
            reasons.append("超过2秒没有新图像，请恢复采集")
        if self.format_switching:
            reasons.append("采集格式正在切换，需重新完成曝光预检")
        if self.restarting or self.camera_phase == "paused":
            reasons.append("采集尚未恢复，请点击“开始采集／刷新预检”")
        capabilities = self.capabilities
        if (not self.capture_ready or (frame is not None
                and (not frame.exposure_verified or not frame.saturation_verified))):
            if isinstance(frame, PreviewFrame) or capabilities.get("profile_verified") is False:
                reasons.append("实时新帧来源与回调一致性尚未验证")
            if not (frame.exposure_verified if frame else capabilities.get("exposure_verified")):
                reasons.append("逐帧曝光关联尚未验证")
            if not (frame.saturation_verified if frame else capabilities.get("saturation_verified")):
                reasons.append("饱和量程尚未验证")
            if not capabilities.get("simulated"):
                report = self.control_report or {}
                if (report.get("source") != capabilities.get("source")
                        or report.get("assembly_version") != capabilities.get("assembly_version")
                        or frame is None or report.get("coordinate_key") != frame.coordinate_key
                        or not self.control_report):
                    reasons.append("缺少匹配当前相机和采集格式的曝光预检报告")
                if not (capabilities.get("exposure_control") and capabilities.get("exposure_owned")):
                    reasons.append("正式测量的曝光控制尚未就绪")
            if not reasons:
                reasons.append("定量测量接口尚未就绪")
        return reasons

    def refresh_plugin_readiness(self):
        reasons = self.measurement_blockers()
        message = ("可设置参数；暂不能开始记录：\n• " + "\n• ".join(reasons)) if reasons else ""
        for identity, panel in self.plugin_panels.items():
            panel.set_measurement_status(message if identity in self.plugins else "")

    def allow_plugin_record(self, identity):
        reasons = self.measurement_blockers()
        if not reasons:
            return True
        self.refresh_plugin_readiness()
        panel = self.plugin_panels.get(identity)
        name = panel.default_title if panel else identity
        message = name + "记录未开始：" + "；".join(reasons) + "。参数已保留。"
        self.capture_label.setText(message)
        self.log_message(message)
        return False

    def allow_guidance_action(self, action):
        if action not in ("confirm_near", "confirm_far"):
            return True
        fresh = (self.capture_ready and self.exposure.state.stable and self.last_stable_fit_ns
                 and time.monotonic_ns() - self.last_stable_fit_ns <= 2_000_000_000)
        if not fresh:
            self.log_message("到位确认暂停：等待新的有效定位结果；参考圈不能作为到位依据。")
        return bool(fresh)

    def level_sim_change(self, *_):
        if isinstance(self.source, Simulator) and self.source.level_mode:
            changed_focus = not np.isclose(self.source.level_focus, self.level_focus.value())
            self.source.level_position_mm = self.level_position.value()
            self.source.level_focus = self.level_focus.value()
            self.exposure.invalidate("模拟位置／调焦改变，等待新帧")
            if changed_focus and "collimation" in self.plugins:
                self.panel_action("collimation", "coupler_changed", {})

    def level_sim_mirror(self, direction):
        if isinstance(self.source, Simulator) and self.source.level_mode:
            self.source.level_tilt += direction*.00002

    def double_height_sim_mirror(self, direction):
        if isinstance(self.source, Simulator) and self.source.double_height_mode:
            index = 1 if self.double_height_mirror.currentIndex() == 0 else 0
            self.source.double_height_kicks[index] += direction*.0003

    def panel_action(self, identity, action, values):
        panel = self.plugin_panels[identity]
        if action == "activate":
            if self.activate(identity):
                self.tabs.setCurrentWidget(panel)
            return
        plugin = self.plugins.get(identity)
        if plugin is None or self.interactive != identity:
            return
        if action in ("record", "confirm_near", "confirm_far"):
            if not self.allow_plugin_record(identity):
                return
            self.measurement_mode()
            if not self.allow_plugin_record(identity):
                return
        if not self.allow_guidance_action(action):
            return
        if action in ("reset", "coupler_changed"):
            self.capture = None
            self.capture_owner = None
        if identity == "waist" and action == "record" and isinstance(self.source, Simulator):
            self.source.waist_position_mm = float(values.get("z_mm", 0))
            self.exposure.invalidate("模拟相机位置改变，等待新曝光稳定")
        if identity == "double_height" and isinstance(self.source, Simulator):
            state = self.plugin_states.get(identity, {}).get("data", {})
            settings = state.get("settings", {})
            stage = state.get("stage")
            if action in ("record", "at_far"):
                self.source.double_height_spacing_mm = settings.get("mirror_spacing_mm", 280)
                self.source.double_height_reference = stage == "reference"
                far = action == "at_far" or stage in ("far", "verify_far")
                self.source.double_height_position_mm = settings.get("ccd2_mm" if far else "ccd1_mm", 1020 if far else 220)
                self.exposure.invalidate("模拟光束／CCD位置改变，等待新帧稳定")
        if identity in ("level", "collimation") and action == "record" and isinstance(self.source, Simulator):
            state = self.plugin_states.get(identity, {}).get("data", {})
            stage = state.get("stage")
            settings = state.get("settings", {})
            if stage in ("coarse_capture", "collimation_capture"):
                z = settings.get("near_mm", 100)+float(values.get("z_mm", state.get("pending_z", 0)))
            elif stage == "level_return":
                z = settings.get("near_mm", 100)
            elif stage == "level_capture":
                z = settings.get("near_mm", 100) if not state.get("level_near_recorded") else settings.get("far_mm", 100*settings.get("distance_ratio", 9))
            else:
                z = self.source.level_position_mm
            self.level_position.setValue(z)
            self.level_sim_change()
        values = {**values, "min_frame_id": self.last_frame.frame_id if self.last_frame else -1}
        try:
            plugin.send({"type": "action", "action": action, "values": values})
        except RuntimeError as error:
            self.log_message(str(error))

    def reset_interactive(self, reason):
        self.capture = None
        if self.interactive and self.interactive in self.plugins:
            try:
                self.plugins[self.interactive].send({"type": "action", "action": "reset", "values": {}})
            except RuntimeError:
                pass
            self.log_message(reason)
        self.overlays.clear()

    def plugin_event(self, identity, event):
        if identity not in self.plugins or self.closing:
            return
        kind = event.get("type")
        if kind == "panel":
            self.plugin_states[identity] = event
            if identity in self.plugin_panels:
                self.plugin_panels[identity].set_event(event)
                self.refresh_plugin_readiness()
            if identity == self.interactive:
                self.guidance_title.setText(event.get("title", "操作引导"))
                self.guidance_text.setText(event.get("text", ""))
                self.set_actions(event.get("actions", []) if identity not in self.plugin_panels else [])
            item = self.plugin_list.currentItem()
            if item and item.data(Qt.ItemDataRole.UserRole) == identity:
                self.plugin_detail.setText(event.get("text", ""))
        elif kind == "overlay":
            self.overlays[identity] = event.get("shapes", [])[:100]
        elif kind == "measurement_mode" and (identity == self.interactive or not self.interactive):
            if identity not in self.plugin_panels:
                self.measurement_mode()
        elif kind == "measurement_request":
            if not self.allow_plugin_record(identity):
                return
            if self.capture or (self.interactive and identity != self.interactive):
                self.log_message("已有测量／引导任务，请等待。")
                return
            self.measurement_mode()
            if self.format_switching:
                self.log_message("正在切换测量格式；新尺寸及曝光预检就绪后请重新开始记录。")
                return
            self.capture_owner = identity
            self.capture = Capture(event["role"], event.get("samples", 20), self.exposure.state.epoch,
                                   self.last_frame.coordinate_key, self.last_frame.frame_id,
                                   reference_radius=event.get("reference_radius"))
            self.capture_label.setText("等待曝光稳定，记录新的有效帧…")
        elif kind == "error":
            self.log_message(f"插件 {identity}：{event.get('message', '运行错误')}")
            self.stop_plugin(identity)
        elif kind == "log":
            self.log_message(f"插件 {identity}：{event.get('message', '')}")

    def save_report(self):
        filename, _ = QFileDialog.getSaveFileName(self, "导出状态报告", "beamic-status.json", "状态报告 (*.json)")
        if not filename:
            return
        from . import __version__
        report = {"application_version": __version__, "simulated": isinstance(self.source, Simulator), "capabilities": getattr(self, "capabilities", {}),
                  "requested_fps": self.rate.requested, "current_target_fps": self.rate.current,
                  "received_fps": self.received_rate.fps, "effective_fit_fps": self.fit_rate.fps,
                  "display_fps": self.display_rate.fps, "images_saved": False,
                  "receive_to_display_p95_ms": float(np.percentile(self.latencies, 95)) if self.latencies else None,
                  "latency_scope": "host_receive_to_paint; camera/vendor latency is not included",
                  "hardware_alignment_acceptance": "pending", "active_plugins": list(self.plugins)}
        moment = self.fit_settings.algorithm == 'laserbeamsize'
        report["spot_definition"] = {"algorithm": self.fit_settings.algorithm,
                                     "center_mode": 'intensity' if moment else self.fit_settings.center_mode,
                                     "boundary_fraction": math.exp(-2) if moment else self.fit_settings.boundary_fraction,
                                     "boundary_kind": 'second_moment_d4sigma' if moment else 'relative_intensity'}
        report["auto_exposure"] = self.exposure.enabled
        report["radius_display"] = {"settings": vars(self.radius_settings), "result": vars(self.radius_readout),
                                    "note": "Pure-mode display estimate; w is w0 only at the waist plane. No measurement validation is granted by a pixel preset."}
        report["display_settings"] = {"mode": self.display_settings.mode,
                                      "levels": vars(self.view.display_levels) if self.view.display_levels else None,
                                      "note": "Display only; numerical frames, exposure and fits are unchanged"}
        report["exposure_policy"] = vars(self.exposure.policy)
        report["exposure_state"] = vars(self.exposure.state)
        report["auto_exposure_decisions"] = list(self.exposure.history)
        report["preview_ui_optimization"] = {'enabled': self.preview_optimizations,
                                             'recent_frames': list(self.ui_frame_timings),
                                             'presence_worker': self.preview_presence_worker.diagnostics()}
        report["camera_phase"] = self.camera_phase
        report["last_control_error"] = self.last_control_error
        report["recent_control_events"] = list(self.control_history)
        report["preview_effective_maximum_us"] = self.exposure.preview_maximum_us
        report["camera_settings"] = {"measurement_full_frame": self.camera_settings.measurement_full_frame,
                                      "requested_format": self.desired_camera_format(), "applied_format": self.applied_camera_format}
        report["callback_to_display_p50_ms"] = float(np.percentile(self.callback_display_latencies, 50)) if self.callback_display_latencies else None
        report["callback_to_display_p95_ms"] = float(np.percentile(self.callback_display_latencies, 95)) if self.callback_display_latencies else None
        report["callback_latency_scope"] = "startup-synchronized vendor callback entry to Qt paint event; excludes exposure/USB before notification and physical screen scanout"
        report["latency_clock_uncertainty_ms"] = getattr(self.source, "clock_uncertainty_ms", None)
        report["preview_priority"] = self.preview_priority_input.isChecked()
        report["fit_p95_ms"] = float(np.percentile(self.fit_times_ms, 95)) if self.fit_times_ms else None
        report["fit_p50_ms"] = float(np.percentile(self.fit_times_ms, 50)) if self.fit_times_ms else None
        report["hierarchical_localization"] = {"settings": vars(self.fit_settings),
                                               "recent": list(self.localization_diagnostics),
                                               "note": "软件分箱不减少SDK全幅读取；n包含硬件倍率；坐标为采集栅格像素；工程余量不是置信区间"}
        report["localization_interval_s"] = self.localization_interval_s
        starts = list(self.analysis_starts)
        intervals = np.diff(starts)
        report["localization_start_interval_p50_s"] = float(np.percentile(intervals, 50)) if len(intervals) else None
        report["localization_start_interval_p95_s"] = float(np.percentile(intervals, 95)) if len(intervals) else None
        report["processed_localization_fps"] = self.processed_rate.fps
        report["measurement_sample_note"] = "正式多帧记录逐个累计有效定位样本；预览帧率不等于定位样本率"
        report["render_p95_ms"] = float(np.percentile(self.view.render_times_ms, 95)) if self.view.render_times_ms else None
        report["host_frame_descriptors_received"] = getattr(self.source, "receive_count", None)
        copies = list(getattr(self.source, "copy_times_ms", []))
        report["host_mapping_copy_p95_ms"] = float(np.percentile(copies, 95)) if copies else None
        report["ui_consumed_fps"] = self.received_rate.fps
        report["diagnostic_recording"] = {k: v for k, v in self.recorder.status.items() if k not in ("frames", "events")}
        report["preview_only"] = isinstance(self.last_frame, PreviewFrame) or self.capabilities.get("preview_only", False)
        report["fps_note"] = "预览收帧速度不代表已验证的相机有效新帧速度" if report["preview_only"] else "有效新帧率仍需实机核查"
        source, generation = self.source, self.source_generation
        def export():
            event = {"kind": "status_report", "report": report, "filename": filename, "generation": generation}
            if isinstance(source, BridgeClient):
                try:
                    event["capabilities"] = source.command("probe")
                except Exception as error:
                    event["probe_error"] = str(error)
            self.signals.operation.emit(event)
        self.pool.submit(export)

    def closeEvent(self, event):
        if self.closing:
            event.accept()
            return
        self.closing = True
        self.tick_timer.stop()
        self.status_timer.stop()
        self.analyzer_stop.set()
        self.frames.set_notify(None)
        self.preview_presence_worker.close()
        self.recorder.notify = lambda status: None
        self.recorder.stop(wait=True)
        self.store.cancel_event.set()
        for plugin in list(self.plugins.values()):
            plugin.close()
        self.plugins.clear()
        if self.source:
            self.source.close()
        # Qt objects must outlive every worker that can emit through them.
        self.analyzer.join()
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.publisher.close()
        event.accept()


def configure_application(application):
    application.setApplicationName("beamic-pro")
    application.setStyle("Fusion")
    application.setStyleSheet("""
        QWidget { background:#111c2d; color:#e1eaf3; font-size:13px; }
        QMainWindow { background:#0b1320; }
        QPushButton { background:#21384d; border:1px solid #38546a; border-radius:6px; padding:8px 10px; }
        QPushButton:hover { background:#2c4f66; }
        QPushButton:checked { background:#235951; }
        QLineEdit,QDoubleSpinBox,QComboBox,QPlainTextEdit,QListWidget { background:#0b1524; border:1px solid #2d4358; border-radius:4px; padding:5px; }
        QGroupBox { border:1px solid #2d4358; border-radius:6px; margin-top:12px; padding:12px; }
        QGroupBox::title { subcontrol-origin:margin; padding:0 6px; color:#9dc5d9; }
        QTabBar::tab { padding:9px 12px; background:#18283a; }
        QTabBar::tab:selected { color:#7ce5cb; background:#254051; }
        QSplitter::handle { background:#24364b; width:5px; }
    """)


def main(argv=None):
    parser = argparse.ArgumentParser(description="beamic pro 光学实验助手")
    parser.add_argument("--demo", action="store_true", help="使用内存模拟光路")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--fps", type=float, default=20., help="目标取图帧率（1～500）；实际速率以设备和SDK能力为准")
    parser.add_argument("--localization-interval", type=float, default=1., help="定位启动间隔（秒）；0为连续，预览独立运行")
    parser.add_argument("--bridge", type=Path, help="启动后连接的本机桥接程序")
    parser.add_argument("--profile", type=Path, help="与 --bridge 配套的设备配置，未知能力仍只允许预览")
    parser.add_argument("--preview-exposure-us", type=float, help="明确设置预览曝光并回读；0为设备最小值，不开放定量测量")
    parser.add_argument("--auto-preview-exposure", action="store_true", help="启用预览曝光50 ms阶梯搜索与未饱和稳定控制，98%%仅参考，不开放定量测量")
    args = parser.parse_args(argv)
    application = QApplication(sys.argv[:1])
    configure_application(application)
    if not 0 <= args.localization_interval <= 60:
        parser.error("定位间隔须在0到60秒之间")
    if not 1 <= args.fps <= 500:
        parser.error("目标取图帧率须在1到500之间")
    if bool(args.bridge) != bool(args.profile) or (args.demo and args.bridge):
        parser.error("--bridge 与 --profile 须同时指定，且不能与 --demo 同时使用")
    if args.preview_exposure_us is not None and (not args.bridge or args.preview_exposure_us < 0):
        parser.error("预览曝光须与 --bridge 配套，并且不小于0")
    window = Window(args.data_dir, args.demo, args.localization_interval)
    window.fps_input.setValue(args.fps)
    window.show()
    if args.bridge:
        QTimer.singleShot(0, lambda: window.connect_bridge(args.bridge, args.profile, preview_exposure_us=args.preview_exposure_us,
                                                        auto_preview_exposure=args.auto_preview_exposure))
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())

