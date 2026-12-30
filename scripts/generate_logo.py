"""Generate crisp 3D glossy Skydive computer-mouse companion logo assets.

Renders at 1024x1024 (4x supersampled relative to 256px display) using analytic
signed-distance fields, smooth ergonomic dome normals, Fresnel icy-white rim
lighting, recessed button split + scroll wheel, and an inlaid pointer chevron.
Outputs 512x512 RGBA PNGs with zero outer drop shadow so Form.Region alpha
contour extraction produces a razor-sharp silhouette.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"


def _srgb_to_linear(c: np.ndarray) -> np.ndarray:
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _linear_to_srgb(c: np.ndarray) -> np.ndarray:
    c = np.clip(c, 0.0, 1.0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * (c ** (1.0 / 2.4)) - 0.055)


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - edge0) / (edge1 - edge0 + 1e-12), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _sd_round_box(px: np.ndarray, py: np.ndarray, bx: float, by: float, r: float) -> np.ndarray:
    qx = np.abs(px) - (bx - r)
    qy = np.abs(py) - (by - r)
    outside = np.sqrt(np.maximum(qx, 0.0) ** 2 + np.maximum(qy, 0.0) ** 2)
    inside = np.minimum(np.maximum(qx, qy), 0.0)
    return outside + inside - r


def _sd_segment(
    px: np.ndarray,
    py: np.ndarray,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> np.ndarray:
    pax, pay = px - ax, py - ay
    bax, bay = bx - ax, by - ay
    h = np.clip((pax * bax + pay * bay) / (bax * bax + bay * bay + 1e-12), 0.0, 1.0)
    return np.sqrt((pax - bax * h) ** 2 + (pay - bay * h) ** 2)


def _sd_mouse_body(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Smooth upright ergonomic wireless computer mouse SDF."""
    # Slightly narrower upper click nose, subtle ergonomic waist, fuller palm rest
    t_y = np.clip((y + 0.84) / 1.68, 0.0, 1.0)
    # Waist pinch near y = -0.10, fuller lower palm near y = +0.35
    width_mod = (
        1.0
        - 0.045 * np.exp(-((y + 0.14) / 0.34) ** 2)
        + 0.045 * np.exp(-((y - 0.34) / 0.38) ** 2)
        - 0.055 * (1.0 - t_y) ** 2.2
    )
    half_w = 0.595 * width_mod
    half_h = 0.825
    # Superellipse exponent (n=2.55) gives tactile Apple-like pebble mouse curvature
    nx = np.abs(x) / (half_w + 1e-6)
    ny = np.abs(y) / half_h
    n = 2.52
    # Slightly rounder top nose, broader bottom heel
    n_local = np.where(y < 0.0, 2.38, 2.66)
    dist_norm = (nx ** n_local + ny ** n_local) ** (1.0 / n_local)
    # Approximate Euclidean SDF
    return (dist_norm - 1.0) * np.minimum(half_w, half_h)


def _sd_pointer_chevron(px: np.ndarray, py: np.ndarray) -> np.ndarray:
    """Crisp inlaid rounded cursor chevron pointing up-left on lower palm rest."""
    # Rotate into local space tilted like a classic desktop pointer
    ang = np.deg2rad(16.0)
    ca, sa = np.cos(ang), np.sin(ang)
    rx = px * ca - py * sa
    ry = px * sa + py * ca

    # Three vertices of a clean compact triangular pointer arrow centered around (0, 0)
    p0 = (0.0, -0.155)     # tip
    p1 = (-0.135, 0.125)   # bottom-left wing
    p2 = (0.0, 0.062)      # inner notch
    p3 = (0.135, 0.125)    # bottom-right wing

    pts = [p0, p1, p2, p3]
    d = np.full_like(rx, 1e9)
    s = np.ones_like(rx)
    for i in range(4):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % 4]
        d = np.minimum(d, _sd_segment(rx, ry, ax, ay, bx, by))
        # Winding/inside check
        cond1 = (ay <= ry) & (by > ry)
        cond2 = (by <= ry) & (ay > ry)
        cross = (bx - ax) * (ry - ay) - (by - ay) * (rx - ax)
        flip = (cond1 & (cross > 0)) | (cond2 & (cross < 0))
        s = np.where(flip, -s, s)

    # Round the corners smoothly by subtracting small corner radius
    return s * d - 0.022


def render_mouse_logo(
    palette: dict[str, tuple[float, float, float]],
    size_hi: int = 1024,
    size_out: int = 512,
) -> Image.Image:
    # Coordinate grid in [-1, 1] with generous ~8.5% transparent padding on all sides
    lin = np.linspace(-1.0, 1.0, size_hi, dtype=np.float32)
    xx, yy = np.meshgrid(lin, lin)

    # Body SDF
    sdf = _sd_mouse_body(xx, yy)
    aa = 2.5 / size_hi  # crisp anti-aliased edge
    body_alpha = 1.0 - _smoothstep(-aa, aa, sdf)

    # Build smooth 3D dome heightfield inside the mouse
    depth = np.clip(-sdf, 0.0, 0.65)
    # Primary sculpted dome + subtle longitudinal crown ridge
    z_dome = np.sqrt(np.clip(1.0 - (1.0 - depth / 0.60) ** 2.15, 0.0, 1.0))
    # Gentle front-to-back ergonomic slope (higher at palm rest, sleek toward click nose)
    slope = 0.08 * np.sin((yy + 0.15) * 2.1) - 0.05 * yy
    z_surf = z_dome * 0.78 + slope * _smoothstep(0.0, 0.18, depth)

    # Carve recessed vertical button split & upper arc separator
    split_v = _sd_segment(xx, yy, 0.0, -0.82, 0.0, -0.17)
    split_v_mask = 1.0 - _smoothstep(0.011, 0.028, split_v)
    # Softly fade split seam at top rim and bottom junction
    split_v_fade = _smoothstep(-0.82, -0.71, yy) * (1.0 - _smoothstep(-0.22, -0.14, yy))
    groove_v = split_v_mask * split_v_fade

    # Subtle curved horizontal seam separating left/right buttons from palm rest
    arc_y = -0.165 - 0.095 * (xx / 0.58) ** 2
    arc_dist = np.abs(yy - arc_y)
    groove_arc = (1.0 - _smoothstep(0.008, 0.024, arc_dist)) * _smoothstep(0.56, 0.44, np.abs(xx))

    grooves = np.maximum(groove_v, groove_arc * 0.75)
    z_surf = z_surf - grooves * 0.085

    # Compute surface normals from heightfield gradient
    gy, gx = np.gradient(z_surf, lin[1] - lin[0])
    nx = -gx * 0.92
    ny = -gy * 0.92
    nz = np.ones_like(z_surf)
    norm = np.sqrt(nx * nx + ny * ny + nz * nz + 1e-8)
    nx, ny, nz = nx / norm, ny / norm, nz / norm

    # Base glossy gradient across the mouse body (icy top -> vivid mid -> deep lower)
    g_t = np.clip((yy * 0.76 + xx * 0.24 + 0.85) / 1.72, 0.0, 1.0)
    c_top = _srgb_to_linear(np.array(palette["top"], dtype=np.float32))
    c_mid = _srgb_to_linear(np.array(palette["mid"], dtype=np.float32))
    c_bot = _srgb_to_linear(np.array(palette["bot"], dtype=np.float32))
    c_rim = _srgb_to_linear(np.array(palette["rim"], dtype=np.float32))
    c_groove = _srgb_to_linear(np.array(palette["groove"], dtype=np.float32))
    c_accent = _srgb_to_linear(np.array(palette["accent"], dtype=np.float32))
    c_wheel_hi = _srgb_to_linear(np.array(palette["wheel_hi"], dtype=np.float32))
    c_wheel_lo = _srgb_to_linear(np.array(palette["wheel_lo"], dtype=np.float32))

    w1 = np.clip(g_t / 0.52, 0.0, 1.0)[..., None]
    w2 = np.clip((g_t - 0.45) / 0.55, 0.0, 1.0)[..., None]
    base = c_top * (1.0 - w1) + c_mid * w1
    base = base * (1.0 - w2) + c_bot * w2

    # Three-point studio lighting in linear space
    l_key = np.array([-0.42, -0.58, 0.70], dtype=np.float32)
    l_key /= np.linalg.norm(l_key)
    diff_key = np.clip(nx * l_key[0] + ny * l_key[1] + nz * l_key[2], 0.0, 1.0)

    l_fill = np.array([0.55, 0.25, 0.79], dtype=np.float32)
    l_fill /= np.linalg.norm(l_fill)
    diff_fill = np.clip(nx * l_fill[0] + ny * l_fill[1] + nz * l_fill[2], 0.0, 1.0)

    # Half-vector specular highlights (primary sharp + secondary broad sheen)
    view = np.array([0.0, 0.0, 1.0], dtype=np.float32)
    h_key = l_key + view
    h_key /= np.linalg.norm(h_key)
    ndh = np.clip(nx * h_key[0] + ny * h_key[1] + nz * h_key[2], 0.0, 1.0)
    spec_sharp = ndh ** 42.0
    spec_broad = ndh ** 7.5

    # Soft studio softbox reflection on upper-left click button
    sx = (xx + 0.19) / 0.25
    sy = (yy + 0.45) / 0.22
    softbox = np.exp(-(sx * sx + sy * sy) * 1.45) * (1.0 - _smoothstep(-0.22, -0.10, yy))
    softbox *= (1.0 - grooves * 0.85)

    # Fresnel icy-white glass rim lighting
    fresnel = np.clip(1.0 - nz, 0.0, 1.0) ** 2.35
    outer_rim = _smoothstep(-0.085, -0.008, sdf) * (1.0 - _smoothstep(-0.004, 0.015, sdf))

    # Ambient occlusion near edges and recessed button grooves
    ao = 0.76 + 0.24 * _smoothstep(0.0, 0.14, depth)
    ao = ao * (1.0 - 0.58 * grooves)

    rgb = base * (0.48 + 0.46 * diff_key[..., None] + 0.22 * diff_fill[..., None]) * ao[..., None]
    rgb += c_groove * (grooves[..., None] * 0.42)
    rgb += np.array([1.0, 1.0, 1.0], dtype=np.float32) * (spec_broad[..., None] * 0.18 + spec_sharp[..., None] * 0.55)
    rgb += c_rim * (softbox[..., None] * 0.24 + fresnel[..., None] * 0.50 + outer_rim[..., None] * 0.58)

    # Scroll-wheel recessed dark well at upper center
    well_sdf = _sd_round_box(xx, yy + 0.455, 0.098, 0.190, 0.088)
    well_mask = 1.0 - _smoothstep(-aa, aa * 1.5, well_sdf)
    rgb = rgb * (1.0 - well_mask[..., None] * 0.88) + c_accent * (well_mask[..., None] * 0.88)

    # Glossy floating pill scroll wheel inside the well
    wheel_sdf = _sd_round_box(xx, yy + 0.462, 0.066, 0.152, 0.062)
    wheel_mask = 1.0 - _smoothstep(-aa, aa, wheel_sdf)
    wheel_t = np.clip((yy + 0.61) / 0.30, 0.0, 1.0)[..., None]
    wheel_curve = np.clip(1.0 - (xx / 0.068) ** 2, 0.0, 1.0)
    wheel_col = (c_wheel_hi * (1.0 - wheel_t) + c_wheel_lo * wheel_t) * (0.58 + 0.48 * wheel_curve[..., None])
    # Tiny crisp specular stripe down left side of scroll wheel
    wheel_spec = np.exp(-((xx + 0.022) / 0.016) ** 2) * np.exp(-((yy + 0.50) / 0.08) ** 2)
    wheel_col += np.array([1.0, 1.0, 1.0], dtype=np.float32) * (wheel_spec[..., None] * 0.65)
    # Subtle grip notches across scroll wheel
    notch = 0.5 + 0.5 * np.cos((yy + 0.462) * 115.0)
    wheel_col *= (0.90 + 0.10 * notch[..., None])
    rgb = rgb * (1.0 - wheel_mask[..., None]) + wheel_col * wheel_mask[..., None]

    # Subtle inlaid pointer-cursor chevron centered on the lower palm rest
    chev_sdf = _sd_pointer_chevron(xx, yy - 0.295)
    chev_mask = 1.0 - _smoothstep(-aa, aa, chev_sdf)
    # Soft recessed inner rim shadow under chevron
    chev_halo = (1.0 - _smoothstep(-0.01, 0.022, chev_sdf)) * (1.0 - chev_mask)
    rgb = rgb * (1.0 - chev_halo[..., None] * 0.26)
    # Slight vertical gradient inside chevron for tactile inlay feel
    chev_t = np.clip((yy - 0.14) / 0.32, 0.0, 1.0)[..., None]
    chev_col = c_accent * (0.85 + 0.28 * chev_t)
    # Thin bright bevel edge on top-left of chevron
    chev_hi = _smoothstep(-0.022, -0.002, chev_sdf) * chev_mask * np.clip((-ny - nx) * 0.6 + 0.35, 0.0, 1.0)
    chev_col += np.array([1.0, 1.0, 1.0], dtype=np.float32) * (chev_hi[..., None] * 0.22)
    rgb = rgb * (1.0 - chev_mask[..., None]) + chev_col * chev_mask[..., None]

    # Crisp thin outer icy-white specular stroke to pop on both dark and light wallpapers
    rim_stroke = _smoothstep(-0.036, -0.012, sdf) * (1.0 - _smoothstep(-0.006, 0.008, sdf))
    rgb = rgb * (1.0 - rim_stroke[..., None] * 0.48) + c_rim * (rim_stroke[..., None] * 0.56)

    srgb = np.clip(_linear_to_srgb(rgb), 0.0, 1.0)
    rgba = np.zeros((size_hi, size_hi, 4), dtype=np.uint8)
    rgba[..., :3] = (srgb * 255.0 + 0.5).astype(np.uint8)
    rgba[..., 3] = (np.clip(body_alpha, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)

    img = Image.fromarray(rgba, mode="RGBA")
    if size_out != size_hi:
        img = img.resize((size_out, size_out), resample=Image.Resampling.LANCZOS)
    return img


def build_swatch_preview(blue_img: Image.Image, amber_img: Image.Image, out_path: Path) -> None:
    """Save 512px + 64px preview swatches on light gray and deep wallpaper blue."""
    canvas = Image.new("RGBA", (620, 260), (242, 245, 249, 255))
    # Right half deep wallpaper blue
    blue_bg = Image.new("RGBA", (310, 260), (28, 108, 178, 255))
    canvas.paste(blue_bg, (310, 0))

    # 128px previews
    b128 = blue_img.resize((128, 128), Image.Resampling.LANCZOS)
    a128 = amber_img.resize((128, 128), Image.Resampling.LANCZOS)
    # 64px previews (actual floating companion size)
    b64 = blue_img.resize((64, 64), Image.Resampling.LANCZOS)
    a64 = amber_img.resize((64, 64), Image.Resampling.LANCZOS)

    canvas.alpha_composite(b128, (22, 24))
    canvas.alpha_composite(a128, (162, 24))
    canvas.alpha_composite(b64, (54, 172))
    canvas.alpha_composite(a64, (194, 172))

    canvas.alpha_composite(b128, (332, 24))
    canvas.alpha_composite(a128, (472, 24))
    canvas.alpha_composite(b64, (364, 172))
    canvas.alpha_composite(a64, (504, 172))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)


def main() -> None:
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    sky_palette = {
        "top": (155 / 255, 238 / 255, 255 / 255),      # #9beeff
        "mid": (43 / 255, 149 / 255, 255 / 255),       # #2b95ff
        "bot": (13 / 255, 82 / 255, 214 / 255),        # #0d52d6
        "rim": (232 / 255, 248 / 255, 255 / 255),      # #e8f8ff
        "groove": (10 / 255, 52 / 255, 130 / 255),     # #0a3482
        "accent": (8 / 255, 36 / 255, 77 / 255),       # #08244d
        "wheel_hi": (255 / 255, 255 / 255, 255 / 255), # #ffffff
        "wheel_lo": (162 / 255, 226 / 255, 255 / 255), # #a2e2ff
    }
    amber_palette = {
        "top": (255 / 255, 229 / 255, 148 / 255),      # #ffe594
        "mid": (245 / 255, 158 / 255, 11 / 255),       # #f59e0b
        "bot": (194 / 255, 94 / 255, 0 / 255),         # #c25e00
        "rim": (255 / 255, 246 / 255, 214 / 255),      # #fff6d6
        "groove": (130 / 255, 62 / 255, 0 / 255),      # #823e00
        "accent": (74 / 255, 32 / 255, 0 / 255),       # #4a2000
        "wheel_hi": (255 / 255, 255 / 255, 255 / 255), # #ffffff
        "wheel_lo": (255 / 255, 222 / 255, 142 / 255), # #ffde8e
    }

    blue_img = render_mouse_logo(sky_palette)
    amber_img = render_mouse_logo(amber_palette)

    blue_path = STATIC_DIR / "skydive-logo.png"
    amber_path = STATIC_DIR / "skydive-logo-amber.png"
    blue_img.save(blue_path)
    amber_img.save(amber_path)

    preview_path = ROOT_DIR / "build" / "logo_preview.png"
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    build_swatch_preview(blue_img, amber_img, preview_path)
    print(f"Saved {blue_path} ({blue_path.stat().st_size} bytes)")
    print(f"Saved {amber_path} ({amber_path.stat().st_size} bytes)")
    print(f"Saved {preview_path} ({preview_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
