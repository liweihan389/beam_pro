"""Ratio-only single-mirror vertical levelling; collimation is a separate plugin."""
from __future__ import annotations
import numpy as np
from beamic_sdk import Plugin
from level_math import ratio_target, verify_height_difference


class LevelPlugin(Plugin):
    def on_activate(self):
        self.settings = dict(distance_ratio=9., ratio_pct=2., height_tol_mm=.01,
                             height_limit_mm=.05, pixel_pitch_um=3.45, magnification=1., scale_pct=2.)
        self.pitch = None
        self.latest = -1
        self.clear()
        self.publish("单镜光高：只填远距/近距，保持CCD同高、同姿态和倍率。只校正竖直方向；准直请使用独立插件。")

    def clear(self):
        self.stage = "setup"
        self.waiting = False
        self.height = {}
        self.target = self.height_result = None
        self.arrivals = 0
        self.reached = False
        self.signature = None
        self.pending_role = None
        self.host.overlay([])

    @staticmethod
    def definition(m):
        return m.coordinate_key, m.center_mode, m.boundary_fraction, m.boundary_kind

    def fields(self):
        if self.stage != "setup":
            return []
        specs = [("distance_ratio", "远距 / 近距", 1.001, 3, ""),
                 ("ratio_pct", "距离比工程公差 ±", 0, 2, " %"),
                 ("height_tol_mm", "CCD高度重复定位公差 ±", 0, 3, " mm"),
                 ("height_limit_mm", "近远允许高差 ≤", .001, 3, " mm"),
                 ("pixel_pitch_um", "有效像元（按帧核对）", .01, 3, " μm"),
                 ("magnification", "成像倍率", .01, 3, " ×"),
                 ("scale_pct", "共同尺度公差 ±", 0, 2, " %")]
        return [dict(id=k, label=label, type="number", value=self.settings[k], minimum=lo,
                     maximum=100000 if k=="distance_ratio" else 10000, decimals=d, suffix=suffix)
                for k, label, lo, d, suffix in specs]

    def publish(self, message):
        if self.stage == "setup":
            actions = [dict(id="configure", label="确认设置，开始近处测量")]
        else:
            actions = []
            if not self.waiting and self.stage in ("level_capture", "level_return"):
                actions.append(dict(id="record", label="记录本点 · 20个有效帧"))
            if not self.waiting and self.stage == "level_guide" and self.reached:
                actions.append(dict(id="confirm_far", label="远处已到目标，记录后回近处"))
            actions.append(dict(id="reset", label="重新设置／开始"))
        self.host.panel("单镜光高", message, actions, fields=self.fields(),
                        data=dict(stage=self.stage, waiting=self.waiting, settings=self.settings,
                                  level_near_recorded="near" in self.height, target=self.target,
                                  reached=self.reached, height_result=self.height_result))

    def on_action(self, action, values):
        try:
            if action in ("reset", "selection_changed"):
                self.clear()
                self.publish("旧记录已清空，请核对距离比和CCD的固定高度。")
            elif action == "configure" and self.stage == "setup":
                s = {k: float(values.get(k,v)) for k,v in self.settings.items()}
                if not np.isfinite(list(s.values())).all() or min(s["magnification"], s["height_limit_mm"]) <= 0:
                    raise ValueError("倍率及允许高差须大于0")
                ratio_target(s["distance_ratio"], 0, 0, 0, 0, s["pixel_pitch_um"],
                             s["height_tol_mm"], s["ratio_pct"], s["scale_pct"])
                if self.pitch is not None and not np.isclose(s["pixel_pitch_um"], self.pitch, rtol=.005):
                    raise ValueError("有效像元与当前帧不一致")
                self.settings = s
                self.minimum_frame = max(self.latest, int(values.get("min_frame_id", -1)))
                self.host.measurement_mode()
                self.begin_level()
            elif action == "record" and not self.waiting and self.stage in ("level_capture", "level_return"):
                self.pending_role = ("level-near-new" if self.stage=="level_return" else
                                     "level-far" if "near" in self.height else "level-near")
                self.waiting = True
                self.host.request_measurement(self.pending_role)
                self.publish("等待曝光稳定，记录20个有效新帧。")
            elif action == "confirm_far" and self.stage == "level_guide" and self.reached:
                self.waiting = True
                self.pending_role = "level-far-new"
                self.host.request_measurement(self.pending_role)
                self.publish("停止调镜，重新记录远处，再返回近处校验。")
        except (ValueError, TypeError, OverflowError) as error:
            self.publish("输入未采用："+str(error))

    def begin_level(self):
        self.stage = "level_capture"
        self.height = {}
        self.target = None
        self.waiting = False
        self.host.overlay([])
        self.publish(
            "将CCD放在近处，保持固定高度。记录近处定位中心；此后仅调整这一面反射镜的竖直指向。"
        )

    def on_measurement(self, measurement):
        if not self.waiting or not measurement.role.startswith("level-"):
            return
        if measurement.role != self.pending_role:
            return
        reference = next(iter(self.height.values()), None)
        if reference and self.definition(measurement) != self.definition(reference):
            self.clear()
            self.publish("坐标或定位定义改变，旧记录已清空，请重新设置。")
            return
        self.waiting = False
        if measurement.role == "level-near":
            self.height["near"] = measurement
            self.publish("近处完成。移动CCD到远处，保持高度、方向和倍率，再记录中心。")
        elif measurement.role == "level-far":
            self.height["far"] = measurement
            s = self.settings
            n = self.height["near"]
            self.target = ratio_target(
                s["distance_ratio"],
                n.center_y,
                measurement.center_y,
                n.uncertainty_px,
                measurement.uncertainty_px,
                s["pixel_pitch_um"] / s["magnification"],
                s["height_tol_mm"],
                s["ratio_pct"],
                s["scale_pct"],
            )
            if self.target["y_px"] < 0 or self.target["y_px"] >= self.shape[0]:
                self.stage = "level_outside"
                self.host.overlay([])
                self.publish(
                    "目标高度超出画面。先粗调单镜或重新选择测量位置，再重新测量；不能按原近处位置代替目标。"
                )
            else:
                self.stage = "level_guide"
                self.arrivals = 0
                self.reached = False
                self.publish(
                    f"相机留在远处。计算目标 y={self.target['y_px']:.2f} px。只调单镜竖直指向，使当前定位中心进入水平目标带；横向位置不作为本次约束。辅助目标带不代替最终近远复测。"
                )
        elif measurement.role == "level-far-new":
            self.height["far_new"] = measurement
            self.stage = "level_return"
            self.host.overlay([])
            self.publish(
                "远处新中心已记录。停止调镜，将CCD返回近处并记录；近处应到计算后的共同高度，而非原近处中心。"
            )
        elif measurement.role == "level-near-new":
            self.height["near_new"] = measurement
            s = self.settings
            f = self.height["far_new"]
            self.height_result = verify_height_difference(
                measurement.center_y,
                f.center_y,
                measurement.uncertainty_px,
                f.uncertainty_px,
                s["pixel_pitch_um"] / s["magnification"],
                s["height_limit_mm"],
                s["height_tol_mm"],
                s["scale_pct"],
            )
            self.stage = "level_done"
            result = self.height_result
            self.publish(
                (
                    "等高通过（按输入误差预算）"
                    if result["passed"]
                    else "等高未达标／精度不足，请重新测量调整"
                )
                + f"\n近远高差 {result['difference_mm']:.4f} mm；绝对高差95%上限 {result['absolute_difference_95_mm']:.4f} mm / 门槛 {result['limit_mm']:.4f} mm。"
            )

    def on_frame(self, frame, fit):
        self.shape = frame.shape
        signature = (frame.coordinate_key, frame.shape, frame.pixel_pitch_um,
                     tuple(frame.metadata.get("selection") or ()))
        if self.signature is not None and self.signature != signature:
            self.clear()
            self.latest = -1
            self.pitch = None
            self.publish("来源、坐标、像元或选区改变，旧记录已清空。")
        self.signature = signature
        if frame.frame_id <= self.latest:
            return
        self.latest = frame.frame_id
        if self.stage == "setup":
            if frame.pixel_pitch_um and frame.pixel_pitch_um != self.pitch:
                self.pitch = frame.pixel_pitch_um
                self.settings["pixel_pitch_um"] = float(self.pitch)
                self.publish("已读取有效像元。填写远距/近距，无需绝对CCD位置。保持CCD同高、同姿态及倍率。")
            return
        if self.height and fit:
            reference = next(iter(self.height.values()))
            if (fit.center_mode, fit.boundary_fraction, fit.boundary_kind) != (reference.center_mode, reference.boundary_fraction, reference.boundary_kind):
                self.clear()
                self.publish("定位定义改变，旧记录已清空。")
                return
        ready = (frame.exposure_verified and frame.saturation_verified
                 and frame.metadata.get("measurement_stable") and frame.metadata.get("quantitative_ready"))
        if self.stage == "level_guide":
            self.minimum_frame = frame.frame_id
            s = self.settings
            half = (
                s["height_limit_mm"]
                * 1000
                * s["distance_ratio"]
                / (s["distance_ratio"]-1)
                / (s["pixel_pitch_um"] / s["magnification"])
            )
            self.host.overlay(
                [
                    {
                        "kind": "horizontal_line",
                        "y": self.target["y_px"],
                        "half_height": half,
                        "label": "单镜等高目标（只约束光高）",
                    }
                ],
                frame.frame_id,
            )
            hit = bool(
                ready
                and fit
                and fit.valid
                and fit.frame_id == frame.frame_id
                and abs(fit.center_y - self.target["y_px"]) <= half
            )
            self.arrivals = self.arrivals + 1 if hit else 0
            reached = self.arrivals >= 3
            if reached != self.reached:
                self.reached = reached
                self.publish(
                    "远处目标已到达：请停止调镜并记录，再返回近处校验。"
                    if reached
                    else "中心尚未稳定进入目标带，继续调整单镜竖直指向。"
                )
            return
