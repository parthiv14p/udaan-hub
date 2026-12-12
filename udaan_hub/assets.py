from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw

from .config import STATIC_DIR


def _lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def _render_fallback_emblem(size: int) -> Image.Image:
    """Fallback geometric UDAAN crest if static/udaan-banner.png is unavailable."""
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (6, 7, 12, 255))
    draw = ImageDraw.Draw(img)
    cx, cy = s * 0.5, s * 0.52
    stroke = max(4, int(s * 0.105))
    box_r = int(s * 0.22)
    draw.arc((cx - box_r, cy - box_r * 0.5, cx + box_r, cy + box_r * 1.1), start=0, end=180, fill=(232, 30, 108, 255), width=stroke)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def _render_emblem(size: int, *, safe_ratio: float = 0.88, rounded: bool = False) -> Image.Image:
    """Render a crisp UDAAN : HIGH FIVE square app icon from the official brand banner."""
    banner_path = STATIC_DIR / "udaan-banner.png"
    if not banner_path.is_file():
        return _render_fallback_emblem(size)

    # Rich pitch-black canvas with subtle central magenta-crimson radial glow so dark artwork pops at all sizes.
    glow_small = Image.new("RGBA", (64, 64))
    gpx = glow_small.load()
    base_col = (5, 6, 10)
    center_col = (44, 9, 26)
    for y in range(64):
        for x in range(64):
            dx = (x - 31.5) / 31.5
            dy = (y - 31.5) / 31.5
            dist = min(1.0, math.hypot(dx, dy))
            t = max(0.0, 1.0 - dist) ** 2.1
            col = _lerp_color(base_col, center_col, t)
            gpx[x, y] = (*col, 255)
    canvas = glow_small.resize((size, size), Image.Resampling.BILINEAR)

    banner = Image.open(banner_path).convert("RGBA")
    # Convert near-black banner pixels softly to transparent so it blends seamlessly over the radial glow.
    bpx = banner.getdata()
    blended_data = []
    for r, g, b, _a in bpx:
        mx = max(r, g, b)
        if mx <= 14:
            blended_data.append((r, g, b, 0))
        elif mx < 34:
            alpha = int(((mx - 14) / 20.0) * 255)
            blended_data.append((r, g, b, alpha))
        else:
            blended_data.append((r, g, b, 255))
    banner.putdata(blended_data)

    target_w = max(8, int(round(size * safe_ratio)))
    ratio = banner.height / max(1, banner.width)
    target_h = max(4, int(round(target_w * ratio)))
    resized = banner.resize((target_w, target_h), Image.Resampling.LANCZOS)

    px = (size - target_w) // 2
    py = (size - target_h) // 2
    canvas.paste(resized, (px, py), resized)

    if size >= 128:
        draw = ImageDraw.Draw(canvas)
        pad = max(3, int(size * 0.04))
        if not rounded:
            # Subtle warm gold top & bottom corner accents inside full-bleed PWA tile.
            pass
        else:
            draw.rounded_rectangle(
                (pad, pad, size - pad, size - pad),
                radius=int(size * 0.22),
                outline=(245, 196, 81, 110),
                width=max(2, int(size * 0.012)),
            )

    if rounded:
        # 2x supersampled mask for silky smooth rounded corners in desktop ICO / tray icons.
        hi = size * 2
        hi_canvas = canvas.resize((hi, hi), Image.Resampling.LANCZOS)
        mask = Image.new("L", (hi, hi), 0)
        mdraw = ImageDraw.Draw(mask)
        pad = max(2, int(hi * 0.02))
        mdraw.rounded_rectangle((pad, pad, hi - pad, hi - pad), radius=int(hi * 0.22), fill=255)
        out = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
        out.paste(hi_canvas, (0, 0), mask)
        return out.resize((size, size), Image.Resampling.LANCZOS)
    return canvas


def ensure_brand_assets(force: bool = False) -> None:
    """Create UDAAN HUB icon and logo assets if they do not exist yet."""
    icons_dir = STATIC_DIR / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)

    targets: list[tuple[Path, int, float, bool]] = [
        (STATIC_DIR / "udaan-logo.png", 256, 0.88, False),
        # Solid full-bleed tiles for Apple Touch Icon & PWA maskable safe zone (82% keeps full logo unclipped).
        (icons_dir / "udaan-180.png", 180, 0.86, False),
        (icons_dir / "udaan-192.png", 192, 0.82, False),
        (icons_dir / "udaan-512.png", 512, 0.82, False),
    ]
    for path, px_size, ratio, rounded in targets:
        if force or not path.exists():
            _render_emblem(px_size, safe_ratio=ratio, rounded=rounded).save(path, format="PNG", optimize=True)

    ico_path = icons_dir / "udaan.ico"
    if force or not ico_path.exists():
        # Rounded tile for crisp Windows desktop / browser favicon / tray icon appearance.
        base = _render_emblem(256, safe_ratio=0.90, rounded=True)
        base.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
