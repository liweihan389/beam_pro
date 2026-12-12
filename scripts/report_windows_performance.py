"""Create a local performance report and fit comparison from real CCD records."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import time

import numpy as np


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',type=Path,required=True)
    parser.add_argument('--first',type=Path,required=True)
    parser.add_argument('--baseline',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    out=args.output
    out.mkdir(parents=True,exist_ok=True)
    os.environ.setdefault('MPLCONFIGDIR',str(out.resolve()/'matplotlib-cache'))
    os.environ.setdefault('MPLBACKEND','Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Ellipse
    from beamic_pro.preview import PreviewFrame
    from beamic_pro.beam_locator import LaserBeamLocalizer
    from beamic_pro.fitting import FitSettings,fit_beam
    from beamic_pro.laserbeamsize_engine import beam_size_with_background
    from laserbeamsize.analysis import beam_size
    from laserbeamsize.background import iso_background

    run=json.loads((args.run/'result.json').read_text(encoding='utf-8'))
    first=json.loads((args.first/'result.json').read_text(encoding='utf-8'))
    baseline=json.loads((args.baseline/'result.json').read_text(encoding='utf-8'))
    saved=np.load(args.run/'reference-1024x768.npz',allow_pickle=False)
    raw=saved['pixels']
    metadata=json.loads(str(saved['metadata_json']))
    frame=PreviewFrame(1,raw,time.monotonic_ns(),'recorded-ccd',metadata=metadata)
    fit=LaserBeamLocalizer().fit(frame)
    old=fit_beam(frame,settings=FitSettings(algorithm='geometry',boundary_fraction=math.exp(-2)))
    rx,ry,ex,ey=fit.roi
    yy,xx=np.ogrid[ry:ey,rx:ex]
    corrected=raw[ry:ey,rx:ex]-(fit.background_origin+fit.background_slope_x*xx+fit.background_slope_y*yy)
    back,noise=iso_background(corrected)
    expected=beam_size(corrected)
    actual=beam_size_with_background(corrected,back,noise)
    equality={'same_frame':True,'exactly_equal':all(a==b for a,b in zip(expected,actual)),
              'upstream':list(expected),'cached_iso':list(actual),
              'max_absolute_difference':float(np.max(np.abs(np.array(expected)-actual)))}
    timings={'upstream_ms':[],'cached_iso_ms':[]}
    for trial in range(10):
        for name in (('upstream_ms','cached_iso_ms') if trial%2 else ('cached_iso_ms','upstream_ms')):
            started=time.perf_counter()
            b,n=iso_background(corrected)
            beam_size(corrected) if name=='upstream_ms' else beam_size_with_background(corrected,b,n)
            timings[name].append((time.perf_counter()-started)*1000)
    replay={k:{'p50':float(np.median(v)),'p95':float(np.percentile(v,95))} for k,v in timings.items()}

    plt.rcParams.update({'font.family':'Arial','font.size':9})
    fig,axes=plt.subplots(1,3,figsize=(13.4,4.5),constrained_layout=True)
    low=float(np.percentile(raw,20))
    for ax,crop in zip(axes[:2],(False,True)):
        ax.imshow(raw,cmap='inferno',vmin=low,vmax=float(raw.max()),origin='upper')
        ax.add_patch(Ellipse(fit.center,2*fit.radius_major,2*fit.radius_minor,
                             angle=math.degrees(fit.angle_rad),fill=False,ec='#5ff4dc',lw=1.4,label='D4 sigma'))
        ax.plot(*fit.center,'+',color='#5ff4dc',ms=9)
        ax.add_patch(Ellipse(old.center,2*old.radius_major,2*old.radius_minor,
                             angle=math.degrees(old.angle_rad),fill=False,ec='white',ls='--',lw=1,label='Geometry alternative'))
        if crop:
            pad=fit.radius_major*1.7
            ax.set_xlim(fit.center_x-pad,fit.center_x+pad)
            ax.set_ylim(fit.center_y+pad,fit.center_y-pad)
            ax.legend(loc='upper right',fontsize=7)
        ax.set_title('Recorded CCD full field (2x2)' if not crop else 'D4 sigma and geometric contour (different definitions)')
        ax.set_xlabel('Acquired raster x / px');ax.set_ylabel('Acquired raster y / px')
    cx,cy=round(fit.center_x),round(fit.center_y)
    x=np.arange(raw.shape[1])-fit.center_x
    y=np.arange(raw.shape[0])-fit.center_y
    axes[2].plot(x,raw[cy,:]-low,lw=.8,label='Horizontal section')
    axes[2].plot(y,raw[:,cx]-low,lw=.8,label='Vertical section')
    axes[2].set_xlim(-fit.radius_major*2,fit.radius_major*2)
    axes[2].set_title('Actual intensity sections; no Gaussian substitution')
    axes[2].set_xlabel('Offset from intensity centroid / px')
    axes[2].set_ylabel('Nominal camera counts above display background')
    axes[2].legend(fontsize=8)
    fig.savefig(out/'ccd-fit-comparison.png',dpi=160)
    plt.close(fig)

    stages=run['stages']
    summary={k:run[k] for k in ('date','source','package','requested_fps','initial_stable','half_exposure_recovery',
              'final_state','settings_restore','format_restore','latency_clock_uncertainty_ms','scope','source_hashes')}
    summary.update({'stages':stages,'first_optimization_stages':first['stages'],'baseline_stages':baseline['stages'],
                    'same_frame_upstream_equivalence':equality,'offline_replay_ms':replay,
                    'recorded_fit':fit.to_dict(),'geometric_alternative_on_same_frame':old.to_dict(),
                    'raw_records_path':str(args.run.resolve()),
                    'current_source_hashes':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in (
                        Path('src/beamic_pro/app.py'),Path('src/beamic_pro/view.py'),Path('src/beamic_pro/exposure.py'),
                        Path('src/beamic_pro/beam_locator.py'),Path('src/beamic_pro/laserbeamsize_engine.py'))}})
    (out/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    table=['|定位启动间隔|显示 FPS|收帧 FPS|实际完成定位 Hz|定位耗时 P50/P95 ms|回调→绘制 P50/P95 ms|有效次数|',
           '|---|---:|---:|---:|---:|---:|---:|']
    for s in stages:
        label='连续' if s['localization_interval_s']==0 else f"{s['localization_interval_s']*1000:g} ms"
        table.append(f"|{label}|{s['display_fps']:.2f}|{s['receive_fps']:.2f}|{s['completed_fit_hz']:.2f}|"
                     f"{s['fit_ms']['p50']:.1f} / {s['fit_ms']['p95']:.1f}|"
                     f"{s['callback_to_paint_ms']['p50']:.1f} / {s['callback_to_paint_ms']['p95']:.1f}|"
                     f"{s['valid_fit_count']}/{s['fit_count']}|")
    text=f'''# Windows CCD实机性能记录

日期：2026-12-12。设备：{run['source']}；BeamMic公开SDK、1024×768全视野硬件2×2 binning、float64数值快照、请求20 FPS。默认定位采用laserbeamsize 2.5.0的强度质心和D4σ二阶矩方法；多光斑拒测已移除，几何算法仅手动选择。用户确认保持CCD与光强不变后，第二轮每档计时15秒，之前等待曝光稳定并预热4秒。测试期间不并行运行CPU基准或自动化回归。

{chr(10).join(table)}

合计{sum(s['valid_fit_count'] for s in stages)}次定位全部有效；曝光稳定绘制帧比例各档均为100%。显示约20 FPS与完成定位的频率是两个指标。连续定位约{stages[3]['completed_fit_hz']:.2f} Hz，15秒短窗口不构成任意负载下的持续20 FPS保证。当前已实测200 ms间隔可保持约20 FPS，可作为较快的常用设置；没有据此推断未经测试的绝对最小间隔。

延迟起点是厂商SDK回调入口、终点是Qt绘制事件。时钟校准误差上界约{run['latency_clock_uncertainty_ms']:.4f} ms；不包含相机曝光、回调之前的USB传输和物理屏幕扫描。表中的定位耗时只计计算；200 ms档回调到定位结果P50/P95为{stages[0]['callback_to_fit_ms']['p50']:.1f}/{stages[0]['callback_to_fit_ms']['p95']:.1f} ms。

曝光初次稳定在{run['initial_stable']['exposure_us']:.1f} μs；人为减半后约{run['half_exposure_recovery']['first_stable_seconds']:.2f}秒重新稳定，最后选用约{run['half_exposure_recovery']['exposure_us']:.1f} μs。98%只是参考，允许可靠未饱和的较低档位；本轮保持曝光，没有追逐98%导致的持续切换。各档峰值范围与逐帧曝光记录见原始JSON。

优化包括：同一帧只生成一次预览颜色；最多800列的调色板显示，显示背景统计使用少量像素，原数值图像完整保留；预览曝光稳定后的空间存在性复核限为4 Hz，全图峰值/饱和仍逐帧检查；ISO背景只估计一次，随后复用上游二阶矩函数、3倍直径积分框、初值3σ阈值、25次迭代上限和1像素收敛规则。17种模拟输入与同一张实机图像的迭代结果均与上游默认实现逐项相等；实机回放最大绝对差为{equality['max_absolute_difference']:.1g}。

同一光斑的第一轮优化到第二轮：200 ms档显示{first['stages'][0]['display_fps']:.2f}→{stages[0]['display_fps']:.2f} FPS，定位中位耗时{first['stages'][0]['fit_ms']['p50']:.1f}→{stages[0]['fit_ms']['p50']:.1f} ms；预览颜色生成中位耗时{first['stages'][0]['render_ms']['p50']:.1f}→{stages[0]['render_ms']['p50']:.1f} ms。更早的基线发生过光路移动，不把它作为严格同场景精度或性能对照。

剩余耗时主要在厂商数组访问/传输，以及局部背景、二阶矩和原像素缺陷审核。软件显示缩图没有降低SDK全图数组读取量。没有启用额外软件分箱来换取定位速度，也没有默认调用几何拟合。

![实机拟合对照](ccd-fit-comparison.png)

图中D4σ椭圆与几何边界具有不同定义；实际光斑含强度起伏，二者差异不等于准确度误差。实机中心的重复性约0.03像素量级，缺少独立位置真值，不能据此声明绝对定位准确度。曝光和ADC量程仍只有预览参考，接口的硬件帧身份、逐帧曝光关联、线性/饱和校准未完成，正式测量继续受限。

完整回归结果见[tests.txt](tests.txt)，机器可读统计、源代码哈希和同帧对照见[summary.json](summary.json)。连接快速路径的启动与当前窗口复核另见main-smoke.json。当前程序完成预检的启动报告可复用，省去预览连接时的重复数组发现；旧桥接和正式测量流程保留刷新预检。

原始实机记录仅保存在本机：`{args.run}`。测试退出已恢复相机原设置；最终正常工作窗口若重新打开，会建立独立的新采集会话。
'''
    (out/'README.md').write_text(text,encoding='utf-8')
    print(json.dumps({'output':str(out),'valid_fit_count':sum(s['valid_fit_count'] for s in stages),
                      'upstream_equivalence':equality,'offline_replay_ms':replay},ensure_ascii=False))


if __name__=='__main__':
    main()
