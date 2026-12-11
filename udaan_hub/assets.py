from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw

from .config import STATIC_DIR


def _lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def _render_emblem(size: int) -> Image.Image:
    """Render a crisp, smooth UDAAN HUB emblem with seamless diagonal gradient and gold spark."""
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))

    # Build a small 64x64 gradient and resize smoothly for fast, seam-free blending.
    g_small = Image.new("RGBA", (64, 64))
    px = g_small.load()
    c_start = (136, 19, 55)   # #881337 deep rose
    c_mid = (225, 29, 72)     # #e11d48 modern crimson
    c_end = (217, 119, 6)     # #d97706 warm amber-gold
    for y in range(64):
        for x in range(64):
            diag = (x * 0.45 + y * 0.55) / 63.0
            if diag < 0.65:
                col = _lerp_color(c_start, c_mid, diag / 0.65)
            else:
                col = _lerp_color(c_mid, c_end, (diag - 0.65) / 0.35)
            px[x, y] = (*col, 255)
    grad = g_small.resize((s, s), Image.Resampling.BILINEAR)

    mask = Image.new("L", (s, s), 0)
    mdraw = ImageDraw.Draw(mask)
    pad = int(s * 0.04)
    radius = int(s * 0.24)
    mdraw.rounded_rectangle((pad, pad, s - pad, s - pad), radius=radius, fill=255)

    badge = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    badge.paste(grad, (0, 0), mask)
    img = Image.alpha_composite(img, badge)

    draw = ImageDraw.Draw(img)

    # Subtle inner glass highlight border.
    inset = pad + max(4, int(s * 0.012))
    draw.rounded_rectangle(
        (inset, inset, s - inset, s - inset),
        radius=max(8, radius - max(4, int(s * 0.012))),
        outline=(255, 255, 255, 65),
        width=max(2, int(s * 0.008)),
    )

    # Smooth U-crest built from crisp rounded arc + clean seamless pillars.
    cx = s * 0.5
    cy = s * 0.53
    stroke = int(s * 0.105)
    box_r = int(s * 0.22)
    arc_top = cy - box_r * 0.5
    arc_bot = cy + box_r * 1.1
    arc_mid_y = (arc_top + arc_bot) * 0.5  # exact 0-degree / 180-degree join line!
    draw.arc(
        (cx - box_r, arc_top, cx + box_r, arc_bot),
        start=0,
        end=180,
        fill=(255, 255, 255, 250),
        width=stroke,
    )
    bar_top = int(cy - s * 0.20)
    bar_bot = int(math.ceil(arc_mid_y)) + 2
    cap_r = int(stroke * 0.5)
    for bx in (cx - box_r, cx + box_r - stroke):
        draw.rectangle((bx, bar_top + cap_r, bx + stroke, bar_bot), fill=(255, 255, 255, 250))
        draw.pieslice((bx, bar_top, bx + stroke, bar_top + stroke), start=180, end=360, fill=(255, 255, 255, 250))

    # Golden 4-point spark star centered above the U.
    star_cy = cy - s * 0.145
    r_outer = s * 0.105
    r_inner = s * 0.034
    star_pts = []
    for i in range(8):
        angle = -math.pi / 2 + i * math.pi / 4
        r = r_outer if i % 2 == 0 else r_inner
        star_pts.append((cx + r * math.cos(angle), star_cy + r * math.sin(angle)))
    draw.polygon(star_pts, fill=(253, 224, 71, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def ensure_brand_assets(force: bool = False) -> None:
    """Create UDAAN HUB icon and logo assets if they do not exist yet."""
    icons_dir = STATIC_DIR / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)

    targets: list[tuple[Path, int]] = [
        (STATIC_DIR / "udaan-logo.png", 256),
        (icons_dir / "udaan-180.png", 180),
        (icons_dir / "udaan-192.png", 192),
        (icons_dir / "udaan-512.png", 512),
    ]
    for path, px_size in targets:
        if force or not path.exists():
            _render_emblem(px_size).save(path, format="PNG")

    ico_path = icons_dir / "udaan.ico"
    if force or not ico_path.exists():
        base = _render_emblem(256)
        base.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
