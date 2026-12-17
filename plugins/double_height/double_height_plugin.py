"""Two-mirror vertical height guidance with one same-height reference."""
from __future__ import annotations
import numpy as np
from beamic_sdk import Plugin
from height_math import targets, target_interval, validate_geometry, verify_reference


class DoubleHeightPlugin(Plugin):
    labels = {'reference': 'CCD1：标准光束（只记录一次）',
              'far': 'CCD2：待调光束', 'near': 'CCD1：待调光束',
              'verify_far': 'CCD2：调后复测', 'verify_near': 'CCD1：调后复测'}

    def on_activate(self):
        self.settings = dict(mirror_spacing_mm=280., ccd1_mm=220., ccd2_mm=1020.,
                             position_tol_mm=2., height_tol_mm=.01, height_limit_mm=.05,
                             pixel_pitch_um=3.45, magnification=1., scale_pct=2.)
        self.pitch = None
        self.latest = -1
        self.shape = None
        self.reset()
        self.publish("记录一次标准光高，依次测待调光束CCD2、CCD1，再计算两面镜的竖直调节目标。")

    def reset(self):
        self.stage = 'setup'
        self.records = {}
        self.waiting = self.reached = False
        self.arrivals = 0
        self.pending_role = None
        self.signature = None
        self.result = self.targets = None
        self.host.overlay([])

    @staticmethod
    def definition(m):
        return m.coordinate_key, m.center_mode, m.boundary_fraction, m.boundary_kind

    def fields(self):
        if self.stage != 'setup':
            return []
        specs = [('mirror_spacing_mm', 'M1 → M2 镜间光程', .001, ' mm'),
                 ('ccd1_mm', 'M2 → CCD1 近处光程', 0, ' mm'),
                 ('ccd2_mm', 'M2 → CCD2 远处光程', .001, ' mm'),
                 ('position_tol_mm', '距离工程公差 ±', 0, ' mm'),
                 ('height_tol_mm', 'CCD高度重复定位公差 ±', 0, ' mm'),
                 ('height_limit_mm', '与标准高度允许偏差 ≤', .001, ' mm'),
                 ('pixel_pitch_um', '有效像元（按帧核对）', .01, ' μm'),
                 ('magnification', '成像倍率', .01, ' ×'),
                 ('scale_pct', '共同尺度公差 ±', 0, ' %')]
        return [dict(id=k, label=label, type='number', value=self.settings[k], minimum=lo,
                     maximum=100000, decimals=3, suffix=suffix) for k, label, lo, suffix in specs]

    def publish(self, text):
        actions = []
        if self.stage == 'setup':
            actions.append(dict(id='configure', label='开始：记录标准光高'))
        elif self.stage in self.labels and not self.waiting:
            actions.append(dict(id='record', label='记录 '+self.labels[self.stage]))
        elif self.stage == 'move_far':
            actions.append(dict(id='at_far', label='已回到CCD2，开始调M2'))
        elif self.stage in ('m2', 'm1') and self.reached:
            actions.append(dict(id='confirm_near' if self.stage=='m2' else 'confirm_far',
                                label='M2到位，开始调M1' if self.stage=='m2' else 'M1到位，开始两处复测'))
        if self.stage != 'setup':
            actions.append(dict(id='reset', label='清空全部，重新开始'))
        rows = [[self.labels[k], f'{v.center_y:.3f}', f'{v.uncertainty_px:.4f}']
                for k, v in self.records.items()]
        self.host.panel('双镜标准光高 · 仅竖直方向', text+'\n移动CCD须保持同高、同姿态、同倍率；两镜后须为无光焦度的传播光路。',
                        actions, fields=self.fields(), table=dict(headers=['记录', 'y / px', '中心统计标准差 / px'], rows=rows),
                        data=dict(stage=self.stage, waiting=self.waiting, reached=self.reached,
                                  settings=self.settings, targets=self.targets, result=self.result,
                                  recorded=list(self.records)))

    def on_action(self, action, values):
        try:
            if action in ('reset', 'selection_changed'):
                self.reset()
                self.publish('旧参考与测量已清空，请重新设置和记录。')
            elif action == 'configure' and self.stage == 'setup':
                s = {k: float(values.get(k, v)) for k, v in self.settings.items()}
                if (not np.isfinite(list(s.values())).all()
                        or min(s['pixel_pitch_um'], s['magnification'], s['height_limit_mm']) <= 0
                        or s['height_tol_mm'] < 0 or not 0 <= s['scale_pct'] <= 20):
                    raise ValueError('像元、倍率或误差预算无效')
                validate_geometry(s['mirror_spacing_mm'], s['ccd1_mm'], s['ccd2_mm'], s['position_tol_mm'])
                if self.pitch is not None and not np.isclose(s['pixel_pitch_um'], self.pitch, rtol=.005):
                    raise ValueError('有效像元与当前帧不一致')
                self.settings = s
                self.stage = 'reference'
                self.host.measurement_mode()
                self.publish('CCD放在CCD1，用已经设定好的标准光束记录标准高度；此参考将用于两个位置。')
            elif action == 'record' and self.stage in self.labels and not self.waiting:
                self.waiting = True
                self.pending_role = 'double-height-'+self.stage
                self.host.request_measurement(self.pending_role)
                self.publish('等待曝光稳定并记录20个有效新帧：'+self.labels[self.stage])
            elif action == 'at_far' and self.stage == 'move_far':
                self.stage = 'm2'
                self.arrivals = 0
                self.reached = False
                self.publish(f"相机留在CCD2，只调下游M2的竖直指向至 y={self.targets['intermediate_y']:.3f} px；M1保持不动。")
            elif action == 'confirm_near' and self.stage == 'm2' and self.reached:
                self.stage = 'm1'
                self.arrivals = 0
                self.reached = False
                self.host.overlay([])
                self.publish(f"相机仍在CCD2，只调上游M1至标准高度 y={self.targets['final_y']:.3f} px；M2保持不动。")
            elif action == 'confirm_far' and self.stage == 'm1' and self.reached:
                self.stage = 'verify_far'
                self.reached = False
                self.host.overlay([])
                self.publish('停止调镜。先在CCD2记录调后光高，再返回CCD1复测。')
        except (ValueError, TypeError, OverflowError) as error:
            self.publish('输入未采用：'+str(error))

    def on_measurement(self, measurement):
        if not self.waiting or measurement.role != self.pending_role:
            return
        self.waiting = False
        reference = self.records.get('reference')
        if reference and self.definition(reference) != self.definition(measurement):
            self.reset()
            self.publish('坐标或定位定义改变，参考与测量已清空。')
            return
        if not np.isfinite([measurement.center_y, measurement.uncertainty_px]).all() or measurement.uncertainty_px < 0:
            self.publish('记录无效，请重新记录当前项。')
            return
        self.records[self.stage] = measurement
        if self.stage == 'reference':
            self.stage = 'far'
            self.publish('标准光高已保存。换为待调光束，将CCD移至CCD2远处后记录。')
        elif self.stage == 'far':
            self.stage = 'near'
            self.publish('CCD2完成。将CCD移至CCD1近处，保持同高、同姿态和倍率后记录。')
        elif self.stage == 'near':
            self.calculate()
        elif self.stage == 'verify_far':
            self.stage = 'verify_near'
            self.publish('CCD2复测完成。将CCD移回CCD1，保持高度，记录调后光高；不要再调镜。')
        elif self.stage == 'verify_near':
            self.result = verify_reference(self.settings, reference, self.records['verify_near'], self.records['verify_far'])
            self.stage = 'done' if self.result['passed'] else 'failed'
            self.publish(('两处均达到标准光高（按输入工程预算）。' if self.result['passed'] else '未通过：至少一处偏差或误差预算过大，请重新测量调整。')
                         +f"\nCCD1偏差 {self.result['ccd1']['error_mm']:.4f} mm，上界 {self.result['ccd1']['budget_upper_mm']:.4f} mm；"
                         +f"CCD2偏差 {self.result['ccd2']['error_mm']:.4f} mm，上界 {self.result['ccd2']['budget_upper_mm']:.4f} mm。")

    def calculate(self):
        s = self.settings
        r, n, f = (self.records[k] for k in ('reference', 'near', 'far'))
        self.targets = targets(s['mirror_spacing_mm'], s['ccd1_mm'], s['ccd2_mm'], r.center_y, n.center_y, f.center_y)
        self.targets['intermediate_interval_px'] = target_interval(s, r, n, f)
        extent = 1.6*np.hypot(f.radius_major*np.sin(f.angle_rad), f.radius_minor*np.cos(f.angle_rad))
        if self.shape is None or any(y-extent < 0 or y+extent > self.shape[0]-1
                                    for y in (self.targets['intermediate_y'], self.targets['final_y'])):
            self.stage = 'outside'
            self.host.overlay([])
            self.publish('竖直目标超出画面或会截断光斑，请先粗调，再重新记录标准与待调光束。')
            return
        self.stage = 'move_far'
        self.publish(f"计算完成。将CCD从CCD1移回CCD2，确认后开始调M2。\nM2中间目标 y={self.targets['intermediate_y']:.3f} px；最终标准高度 y={self.targets['final_y']:.3f} px。不提供未经标定的旋钮圈数。")

    def on_frame(self, frame, fit):
        self.shape = frame.shape
        signature = (frame.coordinate_key, frame.shape, frame.pixel_pitch_um, tuple(frame.metadata.get('selection') or ()))
        if self.signature is not None and signature != self.signature:
            self.reset()
            self.latest = -1
            self.pitch = None
            self.publish('来源、坐标、像元或选区改变，参考与测量已清空。')
        self.signature = signature
        if frame.frame_id <= self.latest:
            return
        self.latest = frame.frame_id
        if self.stage == 'setup':
            if frame.pixel_pitch_um and frame.pixel_pitch_um != self.pitch:
                self.pitch = frame.pixel_pitch_um
                self.settings['pixel_pitch_um'] = float(self.pitch)
                self.publish('已读取有效像元。输入镜间距及M2到两个CCD位置的光程距离。')
            return
        reference = self.records.get('reference')
        if reference and fit and (fit.center_mode, fit.boundary_fraction, fit.boundary_kind) != (reference.center_mode, reference.boundary_fraction, reference.boundary_kind):
            self.reset()
            self.publish('定位定义改变，参考与测量已清空。')
            return
        if self.stage not in ('m2', 'm1'):
            return
        y = self.targets['intermediate_y' if self.stage=='m2' else 'final_y']
        half = self.settings['height_limit_mm']*1000/(self.settings['pixel_pitch_um']/self.settings['magnification'])
        half /= 1+self.settings['ccd2_mm']/self.settings['mirror_spacing_mm']
        self.host.overlay([dict(kind='horizontal_line', y=y, half_height=half,
                                label='M2中间目标' if self.stage=='m2' else '标准光高')], frame.frame_id)
        ready = (fit and fit.valid and fit.frame_id == frame.frame_id and frame.exposure_verified
                 and frame.saturation_verified and frame.metadata.get('measurement_stable')
                 and frame.metadata.get('quantitative_ready'))
        self.arrivals = self.arrivals+1 if ready and abs(fit.center_y-y) <= half else 0
        reached = self.arrivals >= 3
        if reached != self.reached:
            self.reached = reached
            self.publish(('已稳定到位，请停止调镜并确认下一步。' if reached else '尚未稳定进入目标带，请继续调节。')
                         +'相机保持在CCD2；只调'+('M2。' if self.stage=='m2' else 'M1。'))
