"""Reproducible full-frame Windows CPU benchmark, synthetic data only."""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
import hashlib
import math
import os
from pathlib import Path
import platform
import time

import numpy as np
from beamic_sdk import Frame
from beamic_pro.fitting import FitSettings, fit_beam, gaussian
from beamic_pro.localization import AdaptiveLocalizer, block_mean
from beamic_pro.validation import showcase_cases
from beamic_pro.beam_locator import LaserBeamLocalizer


def stats(values):
    return {"median": float(np.median(values)), "p95": float(np.percentile(values, 95)),
            "max": float(max(values))} if values else None


def make_case(diameter_um, ellipse, seed):
    rng = np.random.default_rng(seed)
    h, w = 1536, 2048
    y, x = np.ogrid[:h, :w]
    center = (rng.uniform(710, 1335), rng.uniform(565, 970))
    minor = diameter_um / 3.45 / 2
    major = minor * (rng.uniform(1.12, 1.6) if ellipse else 1)
    angle = rng.uniform(-math.pi/2, math.pi/2) if ellipse else 0
    pixels = gaussian(x, y, 2800, *center, major, minor, angle, 0)
    pixels += 35 + 55*x/w + 27*y/h + rng.normal(0, 3, (h, w))
    frame = Frame(seed, pixels.astype(np.float32), time.monotonic_ns(), 100, 1,
                  'synthetic-native-2048', 4095, pixel_pitch_um=3.45,
                  exposure_verified=True, saturation_verified=True,
                  metadata={'simulated': True, 'binning': 1, 'seed': seed})
    return frame, center, (major, minor), angle


def render_examples(examples, output):
    os.environ.setdefault('MPLCONFIGDIR', str(output.resolve() / 'matplotlib-cache'))
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Ellipse
    fig, axes = plt.subplots(len(examples), 2, figsize=(11, 4.2*len(examples)), squeeze=False)
    for row, (label, frame, truth, radii, angle, old, new, timing) in enumerate(examples):
        margin = max(radii)*1.7
        cx, cy = truth
        x0, x1 = int(cx-margin), int(cx+margin+1)
        y0, y1 = int(cy-margin), int(cy+margin+1)
        for col, (name, fit) in enumerate((('Original geometry', old), (timing.get('algorithm', 'Adaptive geometry'), new))):
            ax = axes[row, col]
            ax.imshow(frame.pixels[y0:y1, x0:x1], origin='lower', extent=(x0-.5, x1-.5, y0-.5, y1-.5), cmap='inferno')
            ax.add_patch(Ellipse(truth, 2*radii[0], 2*radii[1], angle=math.degrees(angle), fill=False, ec='cyan', lw=1.2, ls='--'))
            ax.add_patch(Ellipse(fit.boundary_center, 2*fit.radius_major, 2*fit.radius_minor,
                                 angle=math.degrees(fit.angle_rad), fill=False, ec='lime', lw=1))
            ax.plot(*truth, 'c+', ms=9)
            ax.plot(*fit.center, 'gx', ms=6)
            suffix = '' if col == 0 else f"; n={timing['native_n']}; {timing['total_ms']:.1f} ms"
            ax.set_title(f'{label}: {name}{suffix}\ncenter error {np.linalg.norm(fit.center-truth):.4f} px; minor error {100*(fit.radius_minor/radii[1]-1):+.3f}%')
            ax.set_aspect('equal')
    fig.tight_layout()
    fig.savefig(output/'fit-comparison.png', dpi=150)
    plt.close(fig)


def run(output, algorithm='geometry'):
    output.mkdir(parents=True, exist_ok=False)
    settings = FitSettings(boundary_fraction=math.exp(-2))
    factory = LaserBeamLocalizer if algorithm == 'laserbeamsize' else AdaptiveLocalizer
    warm = showcase_cases()[0].frame
    fit_beam(warm, settings=settings)
    factory().fit(warm, settings=settings)
    rows, examples = [], []
    for diameter in (100, 1000):
        for ellipse in (False, True):
            for index in range(20):
                seed = diameter*100 + int(ellipse)*100 + index
                frame, center, radii, angle = make_case(diameter, ellipse, seed)
                localizer = factory()
                def old_run():
                    start = time.perf_counter()
                    result = fit_beam(frame, settings=settings)
                    return result, (time.perf_counter()-start)*1000
                def new_run():
                    return localizer.fit(frame, settings=settings)
                if index % 2:
                    new = new_run()
                    old, old_ms = old_run()
                else:
                    old, old_ms = old_run()
                    new = new_run()
                timing = localizer.diagnostics()
                # Also exercise the real hardware-2 sampling constraint using
                # mathematical means of the full raster (not physical CCD data).
                hw_frame = replace(frame, pixels=block_mean(frame.pixels, 2),
                                   coordinate_key='synthetic-hardware-2', metadata={'binning': 2, 'simulated': True})
                hw_localizer = factory()
                hw = hw_localizer.fit(hw_frame, settings=settings)
                row = {'diameter_um': diameter, 'ellipse': ellipse, 'seed': seed,
                       'truth_center': center, 'truth_radii': radii, 'truth_angle': angle,
                       'old': {'valid': old.valid, 'center_error_px': float(np.linalg.norm(old.center-center)),
                               'minor_error_percent': 100*(old.radius_minor/radii[1]-1), 'total_ms': old_ms, 'fit': old.to_dict()},
                       'new': {'valid': new.valid, 'center_error_px': float(np.linalg.norm(new.center-center)),
                               'minor_error_percent': 100*(new.radius_minor/radii[1]-1), 'fit': new.to_dict(), **timing},
                       'hardware2': {'valid': hw.valid, 'reason': hw.reason, **hw_localizer.diagnostics()}}
                rows.append(row)
                if index == 0:
                    examples.append((f'{diameter} um '+('ellipse' if ellipse else 'circle'), frame, center, radii, angle, old, new, timing))
                print(json.dumps({'case': len(rows), 'diameter': diameter, 'ellipse': ellipse,
                                  'old_ms': round(old_ms, 2), 'new_ms': round(timing['total_ms'], 2),
                                  'n': timing['native_n'], 'valid': new.valid, 'fallback': timing['fallback'] }), flush=True)
    regressions = []
    for case in showcase_cases():
        localizer = factory()
        before = fit_beam(case.frame)
        after = localizer.fit(case.frame)
        regressions.append({'name': case.name, 'expected_valid': before.valid, 'valid': after.valid,
                            'passed': before.valid == after.valid and set(before.warnings) <= set(after.warnings),
                            'old_reason': before.reason, 'reason': after.reason, **localizer.diagnostics()})
    summaries = []
    for diameter in (100, 1000):
        group = [r for r in rows if r['diameter_um'] == diameter]
        for mode in ('old', 'new'):
            summaries.append({'diameter_um': diameter, 'mode': mode, 'count': len(group),
                              'valid_count': sum(r[mode]['valid'] for r in group),
                              **{key: stats([abs(r[mode][key]) for r in group]) for key in ('center_error_px', 'minor_error_percent', 'total_ms')},
                              'n_counts': {str(n): sum(r['new']['native_n'] == n for r in group) for n in sorted({r['new']['native_n'] for r in group})} if mode == 'new' else {}})
    report = {'platform': platform.platform(), 'processor': platform.processor(), 'python': platform.python_version(),
              'source_hashes': {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (
                  Path(__file__), Path('src/beamic_pro/localization.py'), Path('src/beamic_pro/fitting.py'))},
              'shape': [1536, 2048], 'algorithm':algorithm, 'settings': vars(settings), 'native_pixel_pitch_um': 3.45,
              'threshold': 'exact exp(-2), not rounded 13.5%',
              'simulation_notice': 'Synthetic CPU benchmark; not physical precision acceptance or SDK throughput.',
              'timing_protocol': 'One trial per image, warmed implementations, alternating execution order, 40 independent seeds per diameter; includes original raw validity audit and global guard.',
              'summaries': summaries, 'cases': rows, 'regressions': regressions}
    report['checks'] = {
        'all_native_fits_valid': all(c['new']['valid'] for c in rows),
        'all_native_n_strict': all(c['new']['strict_sampling_ok'] for c in rows),
        'native_100_n1': all(c['new']['native_n'] == 1 for c in rows if c['diameter_um'] == 100),
        'native_1000_sampling_expected': all(c['new']['native_n'] == (1 if algorithm=='laserbeamsize' else 8) for c in rows if c['diameter_um'] == 1000),
        'hardware2_100_all_insufficient': all(not c['hardware2']['valid'] for c in rows if c['diameter_um'] == 100),
        'hardware2_1000_sampling_expected_valid': all(c['hardware2']['valid'] and c['hardware2']['native_n'] == (2 if algorithm=='laserbeamsize' else 8) for c in rows if c['diameter_um'] == 1000),
        'original_validity_regressions': all(c['passed'] for c in regressions)}
    (output/'results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    render_examples(examples, output)
    print(json.dumps({'summary': summaries, 'output': str(output)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--algorithm', choices=['geometry','laserbeamsize'], default='geometry')
    args=parser.parse_args()
    run(args.output,args.algorithm)
