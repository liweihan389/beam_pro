from beamic_sdk import Plugin


class AnalysisPlugin(Plugin):
    def on_activate(self):
        self.last_id = -1
        self.host.panel("基础光斑分析", "等待未饱和的有效边界拟合。")

    def on_frame(self, frame, fit):
        if frame.frame_id == self.last_id:
            return
        self.last_id = frame.frame_id
        if not frame.exposure_verified or not frame.saturation_verified or not frame.metadata.get("quantitative_ready"):
            self.host.panel("基础光斑分析", "设备量程或逐帧曝光尚未核对，当前数据仅供预览。")
        elif fit and fit.valid:
            ellipticity = fit.radius_minor / fit.radius_major
            if fit.boundary_kind == 'second_moment_d4sigma':
                self.host.panel('基础光斑分析', f'laserbeamsize 强度质心：({fit.center_x:.2f}, {fit.center_y:.2f}) px\n'
                                f'D4σ长／短轴直径：{2*fit.radius_major:.2f} / {2*fit.radius_minor:.2f} px\n'
                                f'椭圆率：{ellipticity:.3f}\n{fit.reason}\n'
                                'D4σ与1/e²边界仅对高斯光斑等效；此示例不测量M²或耦合效率。')
                return
            mode = "边界拟合中心" if fit.center_mode == "boundary" else "面积中心"
            self.host.panel("基础光斑分析", f"{fit.boundary_fraction:.1%} 边界长半轴：{fit.radius_major:.2f} px\n"
                            f"短半轴：{fit.radius_minor:.2f} px\n椭圆率：{ellipticity:.3f}\n"
                            f"中心定义：{mode}\n边界几何相对残差：{fit.residual_fraction:.3%}\n"
                            f"{fit.reason}\n"
                            "此示例不测量 M² 或实际耦合效率。")
        else:
            self.host.panel("基础光斑分析", fit.reason if fit else "等待拟合")

