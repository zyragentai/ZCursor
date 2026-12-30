"""Cleanly extract transparent 512x512 RGBA logo (+ amber variant) from a source render.

Usage:
    python scripts/cutout_logo.py [path/to/source-image.jpg]
"""

from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SRC = ROOT_DIR / "static" / "source-logo.png"
STATIC_DIR = ROOT_DIR / "static"
PREVIEW_PATH = ROOT_DIR / "build" / "logo_preview.png"


def make_transparent_cutout(src_path: Path, out_size: int = 512) -> Image.Image:
    rgb = np.asarray(Image.open(src_path).convert("RGB"))
    h, w = rgb.shape[:2]

    # Detect exterior white background via flood-fill from image border ONLY
    # so the glossy white mouse cursor INSIDE the blue mouse stays 100% opaque.
    dist_white = np.linalg.norm(255.0 - rgb.astype(np.float32), axis=2)
    near_white = (dist_white < 34.0).astype(np.uint8)

    ff_mask = np.zeros((h + 2, w + 2), dtype=np.uint8)
    visited_bg = near_white.copy()
    # Mark only connected components touching the border
    num_labels, labels = cv2.connectedComponents(visited_bg, connectivity=4)
    border_labels = set()
    border_labels.update(np.unique(labels[0, :]).tolist())
    border_labels.update(np.unique(labels[h - 1, :]).tolist())
    border_labels.update(np.unique(labels[:, 0]).tolist())
    border_labels.update(np.unique(labels[:, w - 1]).tolist())
    border_labels.discard(0)
    bg_mask = np.isin(labels, list(border_labels))

    # Build soft anti-aliased alpha near the foreground edge (remove white fringe)
    fg_bin = (~bg_mask).astype(np.uint8) * 255
    # Keep only the largest foreground object (the mouse)
    n_fg, fg_labels, fg_stats, _ = cv2.connectedComponentsWithStats(fg_bin, connectivity=8)
    if n_fg > 1:
        largest = 1 + int(np.argmax(fg_stats[1:, cv2.CC_STAT_AREA]))
        fg_bin = (fg_labels == largest).astype(np.uint8) * 255

    # Erode slightly by 1px for crisp rim, then feather edge by ~1.2px
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    fg_eroded = cv2.erode(fg_bin, kernel, iterations=1)
    edge_band = cv2.subtract(fg_bin, cv2.erode(fg_bin, kernel, iterations=2))

    # Compute alpha smoothly in the narrow edge band based on distance from white
    alpha = fg_bin.astype(np.float32)
    band_bool = edge_band > 0
    band_alpha = np.clip((dist_white[band_bool] - 10.0) / 48.0, 0.0, 1.0) * 255.0
    alpha[band_bool] = np.minimum(alpha[band_bool], band_alpha)
    alpha[bg_mask] = 0.0

    # Slight un-premultiply / de-fringe against pure white on semi-transparent border pixels
    out_rgb = rgb.astype(np.float32).copy()
    semi = (alpha > 4.0) & (alpha < 248.0)
    a_frac = np.clip(alpha[semi] / 255.0, 0.08, 1.0)[..., None]
    out_rgb[semi] = np.clip((out_rgb[semi] - (1.0 - a_frac) * 255.0) / a_frac, 0.0, 255.0)

    # Crop tightly around foreground bounding box and center cleanly in square canvas (~8% margin)
    ys, xs = np.where(alpha > 20.0)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    crop_rgba = np.dstack([
        np.clip(out_rgb[y0:y1, x0:x1], 0, 255).astype(np.uint8),
        np.clip(alpha[y0:y1, x0:x1], 0, 255).astype(np.uint8),
    ])
    crop_img = Image.fromarray(crop_rgba, mode="RGBA")

    # Scale so largest dimension fits 88% of out_size (6% transparent margin per side)
    cw, ch = crop_img.size
    target_max = int(out_size * 0.88)
    scale = target_max / float(max(cw, ch))
    nw = max(1, int(round(cw * scale)))
    nh = max(1, int(round(ch * scale)))
    resized = crop_img.resize((nw, nh), resample=Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (out_size, out_size), (0, 0, 0, 0))
    canvas.alpha_composite(resized, ((out_size - nw) // 2, (out_size - nh) // 2))
    return canvas


def make_amber_variant(blue_img: Image.Image) -> Image.Image:
    """Shift sky-blue tones to rich amber-gold while keeping the crisp white cursor arrow."""
    rgba = np.asarray(blue_img).copy()
    bgr = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2BGR)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)

    # Shift blue hues (OpenCV H ~ 85..135) toward warm amber-gold (H ~ 18..28)
    sat = hsv[:, :, 1]
    blue_mask = (hsv[:, :, 0] >= 80.0) & (hsv[:, :, 0] <= 140.0) & (sat > 25.0)
    hsv[blue_mask, 0] = np.clip((hsv[blue_mask, 0] - 80.0) * 0.25 + 16.0, 14.0, 32.0)
    hsv[blue_mask, 1] = np.clip(hsv[blue_mask, 1] * 1.06, 0.0, 255.0)

    out_bgr = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    out_rgb = cv2.cvtColor(out_bgr, cv2.COLOR_BGR2RGB)
    rgba[:, :, :3] = out_rgb
    return Image.fromarray(rgba, mode="RGBA")


def main() -> None:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SRC
    if not src.is_file():
        raise SystemExit(f"Source image not found: {src}")
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_PATH.parent.mkdir(parents=True, exist_ok=True)
    blue = make_transparent_cutout(src, out_size=512)
    amber = make_amber_variant(blue)

    blue_path = STATIC_DIR / "skydive-logo.png"
    amber_path = STATIC_DIR / "skydive-logo-amber.png"
    blue.save(blue_path)
    amber.save(amber_path)

    # Save light + dark swatch preview at 128px and 64px
    preview = Image.new("RGBA", (620, 260), (242, 245, 249, 255))
    preview.paste(Image.new("RGBA", (310, 260), (28, 108, 178, 255)), (310, 0))
    for ox in (0, 310):
        preview.alpha_composite(blue.resize((128, 128), Image.Resampling.LANCZOS), (ox + 22, 24))
        preview.alpha_composite(amber.resize((128, 128), Image.Resampling.LANCZOS), (ox + 162, 24))
        preview.alpha_composite(blue.resize((64, 64), Image.Resampling.LANCZOS), (ox + 54, 172))
        preview.alpha_composite(amber.resize((64, 64), Image.Resampling.LANCZOS), (ox + 194, 172))
    preview.save(PREVIEW_PATH)
    print(f"Saved {blue_path} ({blue_path.stat().st_size} bytes)")
    print(f"Saved {amber_path} ({amber_path.stat().st_size} bytes)")
    print(f"Saved {PREVIEW_PATH} ({PREVIEW_PATH.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
