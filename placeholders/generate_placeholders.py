#!/usr/bin/env python3
"""Generate anonymous mugshot-style silhouette placeholders."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT_DIR = Path(__file__).resolve().parent
WIDTH, HEIGHT = 600, 750
SCALE = 3  # draw large, then downscale for clean edges
BG = (24, 28, 36)
FRAME = (40, 46, 58)
INNER = (32, 37, 48)
SILHOUETTE = (142, 150, 164)
SILHOUETTE_EDGE = (118, 126, 140)
LABEL = (214, 218, 224)
LABEL_MUTED = (154, 160, 172)
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _font(path: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def _rounded_rect(draw: ImageDraw.ImageDraw, box, radius: int, fill) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def _draw_head_and_neck(draw, cx, cy, rx, ry, neck_w, neck_h, color) -> None:
    # Head
    draw.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=color)
    # Neck
    draw.rectangle((cx - neck_w, cy + int(ry * 0.55), cx + neck_w, cy + ry + neck_h), fill=color)


def _draw_shoulders(draw, cx, top, half_w, drop, color, radius: int | None = None) -> None:
    # Shoulder/torso as a wide rounded capsule
    box = (cx - half_w, top, cx + half_w, top + drop)
    draw.rounded_rectangle(box, radius=int(half_w * 0.42) if radius is None else radius, fill=color)


def draw_male(draw, W, H, color) -> None:
    cx = W // 2
    head_cy = int(H * 0.34)
    rx, ry = int(W * 0.152), int(H * 0.124)
    # Simple short-hair bust: oval head, thicker neck, broader shoulders.
    _draw_head_and_neck(draw, cx, head_cy, rx, ry, int(W * 0.062), int(H * 0.07), color)
    _draw_shoulders(draw, cx, head_cy + ry + int(H * 0.018), int(W * 0.36), int(H * 0.40), color)


def draw_female(draw, W, H, color) -> None:
    cx = W // 2
    head_cy = int(H * 0.325)
    rx, ry = int(W * 0.145), int(H * 0.120)
    # Chin-length bob: a wider rounded hair mass, then a clean neck and narrower shoulders.
    hair_rx, hair_ry = int(rx * 1.38), int(ry * 1.28)
    hair_cy = head_cy - int(ry * 0.06)
    draw.rounded_rectangle(
        (cx - hair_rx, hair_cy - hair_ry, cx + hair_rx, hair_cy + hair_ry + int(H * 0.02)),
        radius=int(hair_rx * 0.72),
        fill=color,
    )
    # Soften the bob into a slightly longer side curve (still connected, no holes)
    side_bot = hair_cy + hair_ry + int(H * 0.06)
    for side in (-1, 1):
        sx = cx + side * int(hair_rx * 0.62)
        draw.ellipse(
            (sx - int(W * 0.09), hair_cy + int(hair_ry * 0.15), sx + int(W * 0.09), side_bot),
            fill=color,
        )
    neck_top = hair_cy + hair_ry - int(H * 0.01)
    shoulder_top = neck_top + int(H * 0.055)
    nw = int(W * 0.05)
    # Neck trapezoid flares into the shoulders so nothing is left hollow.
    flare = int(W * 0.12)
    draw.polygon(
        [
            (cx - nw, neck_top - int(H * 0.02)),
            (cx + nw, neck_top - int(H * 0.02)),
            (cx + flare, shoulder_top + int(H * 0.08)),
            (cx - flare, shoulder_top + int(H * 0.08)),
        ],
        fill=color,
    )
    _draw_shoulders(draw, cx, shoulder_top, int(W * 0.275), int(H * 0.35), color, radius=int(W * 0.09))


def draw_unknown(draw, W, H, color) -> None:
    cx = W // 2
    head_cy = int(H * 0.35)
    rx, ry = int(W * 0.15), int(H * 0.125)
    _draw_head_and_neck(draw, cx, head_cy, rx, ry, int(W * 0.05), int(H * 0.055), color)
    _draw_shoulders(draw, cx, head_cy + ry + int(H * 0.022), int(W * 0.31), int(H * 0.37), color)


DRAWERS = {"male": draw_male, "female": draw_female, "unknown": draw_unknown}


def render(kind: str) -> Image.Image:
    W, H = WIDTH * SCALE, HEIGHT * SCALE
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    margin = int(28 * SCALE)
    _rounded_rect(draw, (margin, margin, W - margin, H - margin), int(28 * SCALE), FRAME)
    inner = margin + int(10 * SCALE)
    _rounded_rect(draw, (inner, inner, W - inner, H - inner), int(20 * SCALE), INNER)

    # Silhouette
    DRAWERS[kind](draw, W, H, SILHOUETTE)

    # Soften slightly before downscale
    img = img.filter(ImageFilter.GaussianBlur(radius=0.6 * SCALE / 2))
    img = img.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(img)

    # Label bar at the bottom of the inner frame
    bar_top = HEIGHT - 132
    draw.rounded_rectangle((44, bar_top, WIDTH - 44, HEIGHT - 44), radius=14, fill=FRAME)
    title_font = _font(FONT_PATH, 22)
    sub_font = _font(FONT_REG, 15)
    title = "NO PHOTO AVAILABLE"
    # center title
    tw = draw.textbbox((0, 0), title, font=title_font)
    tx = (WIDTH - (tw[2] - tw[0])) // 2
    draw.text((tx, bar_top + 22), title, font=title_font, fill=LABEL)
    subtitle = "Anonymous placeholder"
    sw = draw.textbbox((0, 0), subtitle, font=sub_font)
    sx = (WIDTH - (sw[2] - sw[0])) // 2
    draw.text((sx, bar_top + 54), subtitle, font=sub_font, fill=LABEL_MUTED)
    return img


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for kind in ("male", "female", "unknown"):
        path = OUT_DIR / f"{kind}.jpg"
        render(kind).save(path, "JPEG", quality=92, optimize=True, subsampling=0)
        print(f"wrote {path} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
