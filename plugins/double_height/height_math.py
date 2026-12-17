"""Unfolded, free-propagation vertical ray geometry. M2 is the distance origin."""
import numpy as np


def validate_geometry(length, near, far, position_tol=0):
    if (not np.isfinite([length, near, far, position_tol]).all()
            or position_tol < 0 or near < 0 or length <= 2*position_tol
            or far-near <= max(1e-9, 2*position_tol)):
        raise ValueError("镜间距须为正，0≤CCD1距离<CCD2距离；镜间距和测量间距须大于两倍位置公差")


def targets(length, near, far, reference_y, near_y, far_y):
    validate_geometry(length, near, far)
    if not np.isfinite([reference_y, near_y, far_y]).all():
        raise ValueError("光高坐标须为有限数")
    slope = (far_y-near_y)/(far-near)
    intercept = near_y-reference_y-near*slope
    # M2 first: k2 = intercept/L-slope. M1 second: k1 = -intercept/L.
    intermediate = far_y+far*(intercept/length-slope)
    return dict(intermediate_y=float(intermediate), final_y=float(reference_y),
                m2_deflection_px_per_mm=float(intercept/length-slope),
                m1_deflection_px_per_mm=float(-intercept/length))


def target_interval(settings, reference, near, far, draws=10000):
    """Conditional 95% interval; mechanical budgets are never averaged over frames."""
    s = settings
    validate_geometry(s['mirror_spacing_mm'], s['ccd1_mm'], s['ccd2_mm'], s['position_tol_mm'])
    rng = np.random.default_rng(819)
    lengths = np.array([s['mirror_spacing_mm'], s['ccd1_mm'], s['ccd2_mm']])
    l, z1, z2 = (lengths+rng.uniform(-s['position_tol_mm'], s['position_tol_mm'], (draws, 3))).T
    pitch = s['pixel_pitch_um']/s['magnification']/1000
    scale = pitch*(1+rng.uniform(-s['scale_pct']/100, s['scale_pct']/100, draws))
    records = [reference, near, far]
    h = np.array([m.center_y for m in records])+rng.normal(0, [m.uncertainty_px for m in records], (draws, 3))
    h += rng.uniform(-s['height_tol_mm'], s['height_tol_mm'], (draws, 3))/scale[:, None]
    slope = (h[:, 2]-h[:, 1])/(z2-z1)
    intercept = h[:, 1]-h[:, 0]-z1*slope
    y = h[:, 0]+(1+z2/l)*intercept
    return np.quantile(y, [.025, .975]).tolist()


def verify_reference(settings, reference, near, far):
    """Conservative engineering upper bounds, not a claimed instrument accuracy."""
    pitch = settings['pixel_pitch_um']/settings['magnification']/1000
    result = {}
    for label, m in [('ccd1', near), ('ccd2', far)]:
        error = (m.center_y-reference.center_y)*pitch
        # 2.24 sigma gives a Bonferroni joint >=95% normal centre-noise budget
        # for the two absolute comparisons; bounded mechanical/scale terms added.
        upper = ((abs(error)+2.24*np.hypot(m.uncertainty_px, reference.uncertainty_px)*pitch)
                 *(1+settings['scale_pct']/100)+2*settings['height_tol_mm'])
        result[label] = dict(error_mm=float(error), budget_upper_mm=float(upper))
    result['passed'] = all(result[k]['budget_upper_mm'] <= settings['height_limit_mm'] for k in ('ccd1', 'ccd2'))
    return result
