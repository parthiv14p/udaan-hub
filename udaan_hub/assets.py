from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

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


def _extract_logo_rgba(im: Image.Image) -> Image.Image:
    rgba = im.convert("RGBA")
    px = list(rgba.getdata())
    out = []
    for r, g, b, _ in px:
        mx = max(r, g, b)
        if mx <= 10:
            out.append((0, 0, 0, 0))
        elif mx < 28:
            out.append((r, g, b, int(((mx - 10) / 18.0) * 255)))
        else:
            out.append((r, g, b, 255))
    rgba.putdata(out)
    return rgba


def _draw_gold_gradient_border(canvas: Image.Image, box: tuple[int, int, int, int], radius: int, width: int) -> None:
    s = canvas.width
    overlay = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    grad = Image.new("RGBA", (64, 64))
    gp = grad.load()
    for y in range(64):
        for x in range(64):
            t = (x * 0.45 + y * 0.55) / 63.0
            c = _lerp_color((254, 240, 138), (217, 119, 6), t)
            gp[x, y] = (*c, 255)
    grad = grad.resize((s, s), Image.Resampling.BILINEAR)

    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, outline=255, width=width)
    overlay.paste(grad, (0, 0), mask)
    canvas.alpha_composite(overlay)


def _render_emblem(size: int, *, maskable: bool = False, rounded: bool = False) -> Image.Image:
    """Render a Sapphire-Gold Jewel app icon from the official UDAAN : HIGH FIVE banner."""
    banner_path = STATIC_DIR / "udaan-banner.png"
    if not banner_path.is_file():
        return _render_fallback_emblem(size)

    # Rich Executive Sapphire top -> Royal Crimson-Magenta heart so icon stands out on both light & dark phone wallpapers.
    bg_sm = Image.new("RGBA", (96, 96))
    sp = bg_sm.load()
    for y in range(96):
        for x in range(96):
            nx = (x - 47.5) / 47.5
            ny = (y - 47.5) / 47.5
            d = min(1.0, math.hypot(nx, ny))
            bg = _lerp_color((29, 78, 216), (88, 12, 58), y / 95.0)
            core = _lerp_color(bg, (190, 24, 93), (max(0.0, 1.0 - d) ** 1.4) * 0.7)
            sp[x, y] = (*core, 255)
    canvas = bg_sm.resize((size, size), Image.Resampling.BICUBIC)

    # Warm golden sunset glow halo behind the central plaque.
    aura = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(aura).ellipse(
        (int(size * 0.12), int(size * 0.14), int(size * 0.88), int(size * 0.86)),
        fill=(251, 191, 36, 78),
    )
    aura = aura.filter(ImageFilter.GaussianBlur(max(2, int(size * 0.08))))
    canvas.alpha_composite(aura)

    # Scale inner plaque + artwork cleanly (more margin on Android maskable circle safe-zone).
    if maskable:
        pl, pt, pr, pb = int(size * 0.10), int(size * 0.22), int(size * 0.90), int(size * 0.78)
        logo_ratio = 0.74
        star_top, star_bot = 0.145, 0.855
    else:
        pl, pt, pr, pb = int(size * 0.045), int(size * 0.17), int(size * 0.955), int(size * 0.83)
        logo_ratio = 0.87
        star_top, star_bot = 0.092, 0.908

    plaque = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pl_rad = max(4, int(size * 0.145))
    ImageDraw.Draw(plaque).rounded_rectangle((pl, pt, pr, pb), radius=pl_rad, fill=(4, 4, 8, 255))
    canvas.alpha_composite(plaque)
    if size >= 24:
        _draw_gold_gradient_border(canvas, (pl, pt, pr, pb), radius=pl_rad, width=max(1, int(size * 0.016)))

    banner = Image.open(banner_path).convert("RGB")
    banner = ImageEnhance.Color(banner).enhance(1.18)
    banner = ImageEnhance.Contrast(banner).enhance(1.08)
    banner = ImageEnhance.Brightness(banner).enhance(1.06)
    logo = _extract_logo_rgba(banner)

    target_w = max(8, int(round(size * logo_ratio)))
    target_h = max(4, int(round(target_w * logo.height / max(1, logo.width))))
    res = logo.resize((target_w, target_h), Image.Resampling.LANCZOS)
    canvas.paste(res, ((size - target_w) // 2, (size - target_h) // 2), res)

    if size >= 96:
        draw = ImageDraw.Draw(canvas, "RGBA")
        cx = size // 2
        for sy_frac, sr_frac in [(star_top, 0.030), (star_bot, 0.025)]:
            sy = int(size * sy_frac)
            sr = int(size * sr_frac)
            ri = max(2, int(sr * 0.32))
            pts = [
                (
                    cx + (sr if i % 2 == 0 else ri) * math.cos(-math.pi / 2 + i * math.pi / 4),
                    sy + (sr if i % 2 == 0 else ri) * math.sin(-math.pi / 2 + i * math.pi / 4),
                )
                for i in range(8)
            ]
            draw.polygon(pts, fill=(254, 240, 138, 245))

    if rounded:
        hi = size * 2
        hi_canvas = canvas.resize((hi, hi), Image.Resampling.LANCZOS)
        mask = Image.new("L", (hi, hi), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, hi, hi),
            radius=int(hi * 0.225),
            fill=255,
        )
        out = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
        out.paste(hi_canvas, (0, 0), mask)
        return out.resize((size, size), Image.Resampling.LANCZOS)
    return canvas


def _write_white_banner(banner_path: Path, out_path: Path) -> None:
    """Create a crisp white-background version of the UDAAN logo with black-edge color decontamination."""
    im = Image.open(banner_path).convert("RGBA")
    px = list(im.getdata())
    out = []
    low, high = 14, 52
    for r, g, b, _ in px:
        mx = max(r, g, b)
        if mx <= low:
            out.append((255, 255, 255, 0))
        elif mx < high:
            a_f = (mx - low) / (high - low)
            a_adj = max(0.0, min(1.0, a_f ** 1.15))
            inv = 1.0 / max(0.22, a_f)
            out.append((
                min(255, int(round(r * inv))),
                min(255, int(round(g * inv))),
                min(255, int(round(b * inv))),
                int(round(a_adj * 255)),
            ))
        else:
            out.append((r, g, b, 255))
    im.putdata(out)
    im = ImageEnhance.Color(im).enhance(1.08)
    white_bg = Image.new("RGBA", (im.width + 48, im.height + 48), (255, 255, 255, 255))
    white_bg.paste(im, (24, 24), im)
    white_bg.convert("RGB").save(out_path, format="PNG", optimize=True)


def ensure_brand_assets(force: bool = False) -> None:
    """Create UDAAN HUB icon and logo assets if they do not exist yet."""
    icons_dir = STATIC_DIR / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)

    banner_path = STATIC_DIR / "udaan-banner.png"
    white_banner_path = STATIC_DIR / "udaan-banner-white.png"
    if banner_path.is_file() and (force or not white_banner_path.exists()):
        _write_white_banner(banner_path, white_banner_path)

    targets: list[tuple[Path, int, bool, bool]] = [
        (STATIC_DIR / "udaan-logo.png", 256, False, True),
        # Solid full-bleed tiles for Apple Touch Icon & crisp PWA icons; maskable keeps circle-crop safe margin.
        (icons_dir / "udaan-180.png", 180, False, False),
        (icons_dir / "udaan-192.png", 192, False, False),
        (icons_dir / "udaan-512.png", 512, False, False),
        (icons_dir / "udaan-maskable-512.png", 512, True, False),
    ]
    for path, px_size, maskable, rounded in targets:
        if force or not path.exists():
            _render_emblem(px_size, maskable=maskable, rounded=rounded).save(path, format="PNG", optimize=True)

    ico_path = icons_dir / "udaan.ico"
    if force or not ico_path.exists():
        base = _render_emblem(256, maskable=False, rounded=True)
        base.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
