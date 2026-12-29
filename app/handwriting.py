"""Render text in uploaded handwriting fonts with a full-color phone scan finish.

Settings accepts multiple fonts. Without one, paper rendering is refused.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from fontTools.ttLib import TTFont
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

DPI = 150
PAGE = (1240, 1754)          # A4 at 150 dpi
MARGIN_X = 105
MARGIN_TOP = 140
MARGIN_BOTTOM = 150
FONT_PX = 40
LINE_H = 68
MAX_PAGES = 12
MAX_FONTS = 8
MAX_BYTES = 8 * 1024 * 1024
_font_lock = threading.RLock()


class HandwritingError(RuntimeError):
    def __init__(self, message: str, code: str = "handwriting_error"):
        super().__init__(message)
        self.code = code


def font_dir() -> Path:
    return Path(os.environ.get("DB_PATH", "/data/rubikon.db")).parent / "fonts"


def bg_path() -> Path:
    return Path(os.environ.get("DB_PATH", "/data/rubikon.db")).parent / "scan-bg.jpg"


def font_path(cfg: dict | None = None) -> Path:
    given = str((cfg or {}).get("handwriting_font") or "").strip()
    return Path(given) if given else font_dir() / "handwriting.ttf"


def _paths(cfg=None) -> dict[str, Path]:
    base = font_path(cfg)
    paths = {"original": base} if base.is_file() else {}
    for path in sorted(base.with_name(base.name + ".variants").glob("*")):
        key, _, name = path.name.partition("-")
        if re.fullmatch("[0-9a-f]{64}", key) and name and path.is_file():
            paths[key] = path
    return paths


def font_list(cfg=None) -> list[dict]:
    with _font_lock:
        return [{"id": key, "name": path.name if key == "original" else path.name.partition("-")[2]}
                for key, path in _paths(cfg).items()]


def configured(cfg: dict | None = None) -> bool:
    return bool(font_list(cfg))


def _load(data: bytes):
    try:
        font = ImageFont.truetype(io.BytesIO(data), FONT_PX)
        with TTFont(io.BytesIO(data), lazy=True) as face:
            cmap = face.getBestCmap()
            if not cmap or face.flavor:
                raise ValueError("Expected a Unicode TTF or OTF")
            return font, set(cmap)
    except Exception as exc:
        raise HandwritingError("That file is not a usable Unicode font (TTF or OTF).", "bad_font") from exc


def save_fonts(files: list[tuple[str, bytes]], cfg=None) -> list[Path]:
    """Validate the whole batch first. Names are labels; content identifies a variant."""
    with _font_lock:
        paths = _paths(cfg)
        if "original" in paths:
            original = paths.pop("original")
            paths[hashlib.sha256(original.read_bytes()).hexdigest()] = original
        pending = {}
        result = []
        for name, data in files:
            if len(data) > MAX_BYTES:
                raise HandwritingError("The font is larger than 8 MB.", "too_big")
            key = hashlib.sha256(data).hexdigest()
            if key not in paths:
                if len(paths) >= MAX_FONTS:
                    raise HandwritingError(f"Keep at most {MAX_FONTS} handwriting fonts.", "too_many")
                _load(data)
                label = re.sub(r"[^\w. -]", "_", Path(name).name)[:46] or "font.ttf"
                base = font_path(cfg)
                path = base.with_name(base.name + ".variants") / f"{key}-{label}"
                paths[key] = path
                pending[path] = data
            result.append(paths[key])
        try:
            for path, data in pending.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(".upload")
                tmp.write_bytes(data)
                tmp.replace(path)
        except OSError as exc:
            for path in pending:
                path.unlink(missing_ok=True)
            raise HandwritingError("Could not store handwriting fonts.") from exc
        return result


def save_font(data: bytes, cfg: dict | None = None) -> Path:
    return save_fonts([("handwriting.ttf", data)], cfg)[0]


def remove_font(cfg: dict | None = None, font_id: str | None = None) -> None:
    with _font_lock:
        paths = _paths(cfg)
        if font_id is not None and font_id not in paths:
            raise HandwritingError("Unknown handwriting font.", "not_found")
        for key, path in paths.items():
            if font_id is None or key == font_id:
                path.unlink(missing_ok=True)
                if key == "original":
                    Path(str(path) + ".sha256").unlink(missing_ok=True)


_X_CHARS = "acemnorsuvwxz"   # lowercase without ascenders or descenders
X_HEIGHT = 0.4 * FONT_PX     # every face is scaled to this x-height (Caveat's own at FONT_PX)
MAX_STROKE = 2.0             # px added to each side of a light face's strokes; more would fill small loops
_draw_text = ImageDraw.ImageDraw.text   # measuring must not go through a patched text()


def _ink(font, chars: str = _X_CHARS) -> tuple[float, float] | None:
    """Median ink height and ink bottom (px below the baseline) of the face's x-height letters."""
    heights, bottoms = [], []
    size = round(font.size * 3)
    for char in chars:
        mask = Image.new("L", (size, size))
        _draw_text(ImageDraw.Draw(mask), (size // 3, size * 2 // 3), char, font=font, fill=255, anchor="ls")
        box = mask.getbbox()
        if box:
            heights.append(box[3] - box[1])
            bottoms.append(box[3] - size * 2 // 3)
    if len(heights) < 3:
        return None
    heights.sort()
    bottoms.sort()
    return heights[len(heights) // 2], bottoms[len(bottoms) // 2]


def _normalise(data: bytes, font):
    """Scale a face to X_HEIGHT and return (font, dy) that puts its letters on the baseline.

    Uploaded handwriting fonts are often drawn small and high in the em box (the owner's 'My Handwriting'
    sits ~0.3 em above the baseline at half Caveat's size), so mixing faces letter by letter made the
    letters jump up and down. A fixed target keeps the result independent of the order of the faces."""
    ink = _ink(font)
    if not ink:
        return font, 0.0
    scale = min(2.5, max(0.5, X_HEIGHT / ink[0]))
    if abs(scale - 1) > 0.04:
        font = ImageFont.truetype(io.BytesIO(data), max(8, round(FONT_PX * scale)))
        ink = _ink(font) or ink
    return font, -float(ink[1])


def _pen_width(data: bytes, size: float) -> float | None:
    """Median stroke width (px at [size]) of the x-height letters, from ink area over outline length."""
    zoom = 4   # thin strokes are only a pixel or so wide at the drawing size
    font = ImageFont.truetype(io.BytesIO(data), round(size * zoom))
    widths = []
    for char in _X_CHARS:
        left, top, right, bottom = map(round, font.getbbox(char, anchor="ls"))
        if right <= left or bottom <= top:
            continue
        mask = Image.new("L", (right - left + 8, bottom - top + 8))
        _draw_text(ImageDraw.Draw(mask), (4 - left, 4 - top), char, font=font, fill=255, anchor="ls")
        mask = mask.point(lambda p: 255 if p > 127 else 0)
        area = mask.histogram()[255]
        edge = area - mask.filter(ImageFilter.MinFilter(3)).histogram()[255]
        if edge:
            widths.append(2 * area / edge / zoom)
    if len(widths) < 3:
        return None
    widths.sort()
    return widths[len(widths) // 2]


def _fonts(cfg):
    """Load every face as (font, characters, dy, stroke), matched in size, baseline and pen width.

    Lighter faces are stroked up to the boldest one, never the reverse: thinning can break a stroke."""
    with _font_lock:
        blobs = [p.read_bytes() for p in _paths(cfg).values()]
    if not blobs:
        raise HandwritingError("Upload a handwriting font first.", "no_font")
    fonts = []
    for data in blobs:
        font, cmap = _load(data)
        font, dy = _normalise(data, font)
        fonts.append((font, cmap, dy, _pen_width(data, font.size)))
    boldest = max((face[3] or 0.0 for face in fonts), default=0.0)
    matched = []
    for font, cmap, dy, pen in fonts:
        stroke = min(MAX_STROKE, (boldest - pen) / 2) if pen else 0.0
        # The added ink also reaches below the letters; lift them back onto the baseline.
        matched.append((font, cmap, dy - stroke, stroke))
    return matched


def _clamp(value: float, lo: int = 0, hi: int = 255) -> int:
    return max(lo, min(hi, round(value)))


_SPINE_MODES = {"", "left", "right", "both"}


def _normalize_spine(book_spine: str = "") -> str:
    mode = str(book_spine or "").strip().lower()
    if mode not in _SPINE_MODES:
        raise HandwritingError("book_spine must be '', 'left', 'right', or 'both'.", "bad_spine")
    return mode


def _paper(rng: random.Random, size: tuple[int, int] = PAGE, spine: str = "") -> Image.Image:
    """Full-color paper with patchy uneven lighting, bend shading, color casts and tiny specks."""
    tint_r = rng.uniform(-1.5, 2.5)
    tint_g = rng.uniform(-1.0, 1.2)
    tint_b = rng.uniform(-2.8, 2.2)
    lx = rng.uniform(0.25, 0.75)
    ly = rng.uniform(0.20, 0.65)
    grad_x = rng.uniform(-10.0, 10.0)
    grad_y = rng.uniform(-10.0, 10.0)

    # Pick 2-3 organic shadow/color-cast clouds near edges/corners (like real indoor phone scans).
    clouds = []
    for _ in range(rng.randint(2, 3)):
        side = rng.choice(("tl", "tr", "bl", "br", "l", "r", "b"))
        cx = {"tl": 0.05, "tr": 0.95, "bl": 0.08, "br": 0.92, "l": 0.02, "r": 0.98, "b": rng.uniform(0.2, 0.8)}[side]
        cy = {"tl": 0.05, "tr": 0.05, "bl": 0.94, "br": 0.94, "l": rng.uniform(0.2, 0.8), "r": rng.uniform(0.2, 0.8), "b": 0.97}[side]
        rad = rng.uniform(0.22, 0.45)
        strength = rng.uniform(12.0, 28.0)
        warm = rng.choice((-1.0, 1.0)) * rng.uniform(3.5, 9.0)
        clouds.append((cx + rng.uniform(-0.08, 0.08), cy + rng.uniform(-0.08, 0.08), rad, strength, warm))

    # Subtle physical fold/bend shading ridge across the sheet.
    has_crease = rng.random() < 0.75
    crease_angle = rng.uniform(-0.35, 0.35) + (math.pi / 2 if rng.random() < 0.45 else 0.0)
    crease_pos = rng.uniform(0.28, 0.72)
    crease_w = rng.uniform(0.035, 0.075)
    crease_amp = rng.uniform(6.0, 14.0)

    cols, rows = 14, 20
    pixels = []
    for y in range(rows):
        v = y / (rows - 1)
        for x in range(cols):
            u = x / (cols - 1)
            dist2 = (u - lx) ** 2 + (v - ly) ** 2
            falloff = min(22.0, 14.0 * dist2)
            edge = max(0.0, (abs(u - 0.5) * 2) ** 3 + (abs(v - 0.5) * 2) ** 3 - 0.7) * 6.5
            base = 256.5 - falloff - edge + rng.uniform(-2.2, 2.2)
            warmth = (u - 0.5) * grad_x + (v - 0.5) * grad_y

            for cx, cy, rad, strength, warm in clouds:
                d2 = ((u - cx) ** 2 + (v - cy) ** 2) / (rad * rad)
                if d2 < 2.2:
                    wgt = math.exp(-d2 * 1.4)
                    base -= strength * wgt
                    warmth += warm * wgt

            if has_crease:
                proj = (u - 0.5) * math.cos(crease_angle) + (v - 0.5) * math.sin(crease_angle) + 0.5
                d = (proj - crease_pos) / crease_w
                # Asymmetric light-and-shadow fold ridge (brighter on one slope, shaded on the other).
                base -= crease_amp * math.exp(-d * d) * (0.6 + 0.5 * math.tanh(d))

            # Realistic 3D open-book gutter shadow & arch highlight when scanning a book page.
            if spine in ("left", "both"):
                if u < 0.24:
                    g_wide = (1.0 - u / 0.24) ** 2.1
                    base -= 34.0 * g_wide
                    warmth -= 4.5 * g_wide
                if u < 0.065:
                    g_deep = (1.0 - u / 0.065) ** 1.7
                    base -= 48.0 * g_deep
                    warmth -= 3.0 * g_deep
                elif 0.24 <= u <= 0.54:
                    crest = math.sin(math.pi * (u - 0.24) / 0.30)
                    base += 5.5 * crest
            if spine in ("right", "both"):
                ru = 1.0 - u
                if ru < 0.24:
                    g_wide = (1.0 - ru / 0.24) ** 2.1
                    base -= 34.0 * g_wide
                    warmth -= 4.5 * g_wide
                if ru < 0.065:
                    g_deep = (1.0 - ru / 0.065) ** 1.7
                    base -= 48.0 * g_deep
                    warmth -= 3.0 * g_deep
                elif 0.24 <= ru <= 0.54:
                    crest = math.sin(math.pi * (ru - 0.24) / 0.30)
                    base += 5.5 * crest

            r = _clamp(base + tint_r + warmth * 0.55 + rng.uniform(-1.1, 1.1))
            b = _clamp(base + tint_b - warmth * 0.65 + rng.uniform(-1.2, 1.2))
            g = _clamp(base + tint_g + warmth * 0.05 + rng.uniform(-0.9, 0.9))
            pixels.append((r, g, b))

    field = Image.new("RGB", (cols, rows))
    field.putdata(pixels)
    paper = field.resize(size, Image.Resampling.BICUBIC)

    # Medium-frequency paper-wave mottle (uneven desk contact & paper texture).
    mcols, mrows = 24, 34
    mottle = Image.new("RGB", (mcols, mrows))
    mottle.putdata([
        (
            _clamp(128 + rng.uniform(-4.5, 4.5)),
            _clamp(128 + rng.uniform(-4.0, 4.0)),
            _clamp(128 + rng.uniform(-4.8, 4.8)),
        )
        for _ in range(mcols * mrows)
    ])
    mottle = mottle.resize(size, Image.Resampling.BICUBIC)
    paper = ImageChops.add(paper, mottle, offset=-128)

    # Sparse tiny dust specks / stray graphite dots like real scanned sheets.
    draw = ImageDraw.Draw(paper)
    w, h = size
    for _ in range(rng.randint(6, 14)):
        sx = rng.randint(25, max(26, w - 25))
        sy = rng.randint(25, max(26, h - 25))
        shade = rng.randint(115, 200)
        col = (_clamp(shade + rng.randint(-6, 6)), shade, _clamp(shade + rng.randint(-6, 8)))
        draw.ellipse((sx - 1, sy - 1, sx + 1, sy + 1), fill=col)
    return paper


@dataclass
class Glyph:
    text: str
    font: ImageFont.FreeTypeFont
    scale_x: float
    advance: float
    dy: float = 0.0
    stroke: float = 0.0


@dataclass
class Word:
    runs: list[Glyph]
    width: float


def _wrap(fonts, text: str, width: int, space: float, rng: random.Random) -> list[list[Word]]:
    """Pick each face once so line breaking and drawing use identical advances."""
    lines = []
    primary = fonts[0][0]
    for raw in unicodedata.normalize("NFC", text).splitlines():
        line = []
        used = 0.0
        for word in raw.split():
            runs = []
            size = 0.0
            for char in word:
                choices = [(face[0], *face[2:])
                           for face in fonts if ord(char) in face[1]]
                font, *fit = rng.choice(choices) if choices else (primary, *fonts[0][2:])
                scale_x = rng.uniform(0.96, 1.04)
                advance = max(0.0, font.getlength(char) * scale_x + rng.uniform(-0.55, 0.65))
                if runs and size + advance > width:
                    if line:
                        lines.append(line)
                    lines.append([Word(runs, size)])
                    line, used, runs, size = [], 0.0, [], 0.0
                runs.append(Glyph(char, font, scale_x, advance, *fit))
                size += advance
            if line and used + size > width:
                lines.append(line)
                line, used = [], 0.0
            line.append(Word(runs, size))
            used += size + space
        lines.append(line)
    return lines


def _glyph_mask(glyph: Glyph, rng: random.Random) -> tuple[Image.Image, int, int]:
    """Transform around the baseline, allowing room for accents and overhangs."""
    left, top, right, bottom = map(round, glyph.font.getbbox(
        glyph.text, anchor="ls", stroke_width=glyph.stroke))
    pad = 8
    x, y = pad - left, pad - top
    mask = Image.new("L", (right - left + 2 * pad, bottom - top + 2 * pad))
    ImageDraw.Draw(mask).text((x, y), glyph.text, font=glyph.font, anchor="ls", fill=232,
                              stroke_width=glyph.stroke)
    weight = rng.uniform(-0.12, 0.16)
    edge = ImageFilter.MaxFilter(3) if weight > 0 else ImageFilter.MinFilter(3)
    mask = Image.blend(mask, mask.filter(edge), abs(weight))

    # Pillow maps output back to source. Combine small-angle rotation, slant,
    # scaling and vertical jitter in one resampling pass to keep strokes sharp.
    angle = rng.uniform(-0.032, 0.032)
    a, b = 1 / glyph.scale_x, angle + rng.uniform(-0.04, 0.04)
    d, e = -angle, rng.uniform(0.96, 1.04)
    matrix = (a, b, x - a * x - b * y, d, e, y - d * x - e * y + rng.uniform(-0.65, 0.65))
    mask = mask.transform(mask.size, Image.Transform.AFFINE, matrix, Image.Resampling.BICUBIC)
    return mask, x, y


def _baseline(rng: random.Random) -> list[float]:
    """Smoothly join irregularly spaced heights across the entire line, including gaps."""
    curve = []
    start = rng.uniform(-4, 4)
    while len(curve) < PAGE[0]:
        end = rng.uniform(-4, 4)
        span = rng.randint(165, 300)
        for i in range(min(span, PAGE[0] - len(curve))):
            t = i / span
            curve.append(start + (end - start) * t * t * (3 - 2 * t))
        start = end
    return curve


def _write_page(page: Image.Image, lines: list[list[Word]], space: float, rng: random.Random):
    base_r = rng.randint(20, 36)
    base_g = base_r + rng.randint(0, 6)
    base_b = base_g + rng.randint(5, 20)
    y = MARGIN_TOP
    for index, line in enumerate(lines):
        if y + LINE_H > PAGE[1] - MARGIN_BOTTOM:
            return lines[index:]
        baseline = _baseline(rng)
        x = MARGIN_X + rng.uniform(-3, 3)
        for word in line:
            delta = rng.randint(-10, 18)
            ink = (
                _clamp(base_r + delta + rng.randint(-3, 3), 10, 95),
                _clamp(base_g + delta + rng.randint(-3, 3), 10, 95),
                _clamp(base_b + delta + rng.randint(-3, 4), 14, 110),
            )
            for glyph in word.runs:
                mask, ox, oy = _glyph_mask(glyph, rng)
                # Slight paper-tooth / pen-pressure roughness on strokes so they aren't vector-smooth.
                mw, mh = mask.size
                tooth = Image.frombytes("L", (mw, mh), rng.randbytes(mw * mh))
                tooth = tooth.filter(ImageFilter.GaussianBlur(0.55))
                tooth = tooth.point(lambda p: _clamp(215 + (p - 127.5) * 0.45))
                mask = ImageChops.multiply(mask, tooth)
                drift = baseline[min(round(x + glyph.advance / 2), PAGE[0] - 1)]
                page.paste(ink, (round(x) - ox, y + FONT_PX + round(drift + glyph.dy) - oy), mask)
                x += glyph.advance
            x += space
        y += LINE_H
    return []


def _magic_color_lut() -> list[int]:
    """Phone-scanner Magic Color curve: punchy dark ink, blown-out bright paper, kept shadow tints."""
    lut = []
    for i in range(256):
        if i < 105:
            v = i * 0.82
        elif i < 216:
            t = (i - 105) / 111.0
            v = 86.1 + t * (222.0 - 86.1)
        else:
            t = (i - 216) / 39.0
            # Aggressive highlight shoulder like CamScanner / iOS Notes auto-enhance.
            v = 222.0 + 33.0 * (1.0 - (1.0 - t) ** 2.35)
        lut.append(_clamp(v))
    return lut


_MAGIC_LUT = _magic_color_lut() * 3


def _bend_mesh(w: int, h: int, pad: int, rng: random.Random, spine: str = "") -> list:
    """Build a continuous non-planar MESH warp simulating paper bend, curl, wave and perspective."""
    gx, gy = 14, 20

    # Coherent camera perspective + slight rotation.
    tilt = rng.uniform(-14.0, 14.0)
    key_x = rng.uniform(-16.0, 16.0)
    key_y = rng.uniform(-12.0, 12.0)

    # Physical paper bow/curl (page arching slightly from binding or desk curl).
    bow_x = rng.uniform(-14.0, 14.0)
    bow_y = rng.uniform(-16.0, 16.0)
    spine_pinch = rng.uniform(34.0, 52.0) if spine else 0.0
    spine_compress = rng.uniform(12.0, 22.0) if spine else 0.0
    if spine == "left":
        curl_side = "left"
    elif spine == "right":
        curl_side = "right"
    else:
        curl_side = rng.choice(("left", "right", "top", "bottom"))
    curl_amp = rng.uniform(8.0, 18.0)

    # 2D paper waviness (sheet doesn't lie dead flat).
    w1_fx, w1_fy = rng.uniform(1.0, 2.2), rng.uniform(0.8, 1.8)
    w1_px, w1_py = rng.uniform(0, math.tau), rng.uniform(0, math.tau)
    w1_ax, w1_ay = rng.uniform(3.5, 8.5), rng.uniform(4.5, 10.0)
    w2_fx, w2_fy = rng.uniform(1.6, 3.0), rng.uniform(1.5, 2.8)
    w2_px, w2_py = rng.uniform(0, math.tau), rng.uniform(0, math.tau)
    w2_ax, w2_ay = rng.uniform(2.0, 5.0), rng.uniform(2.0, 5.5)

    # Auto-crop edge bias: 2-3 edges show a natural tapered strip of desk background,
    # never on the book spine side(s) when book_spine is set.
    allowed = [e for e in ("left", "right", "top", "bottom")
               if not (e == "left" and spine in ("left", "both"))
               and not (e == "right" and spine in ("right", "both"))]
    count = min(len(allowed), rng.choice((2, 3)))
    show_edges = set(rng.sample(allowed, k=count)) if count else set()
    inset_l = (rng.uniform(10.0, 18.0) if spine in ("left", "both")
               else (-rng.uniform(14.0, 34.0) if "left" in show_edges else rng.uniform(-10.0, 4.0)))
    inset_r = (rng.uniform(10.0, 18.0) if spine in ("right", "both")
               else (-rng.uniform(14.0, 34.0) if "right" in show_edges else rng.uniform(-10.0, 4.0)))
    inset_t = -rng.uniform(12.0, 30.0) if "top" in show_edges else rng.uniform(-8.0, 4.0)
    inset_b = -rng.uniform(12.0, 30.0) if "bottom" in show_edges else rng.uniform(-8.0, 4.0)

    def src_point(u: float, v: float) -> tuple[float, float]:
        # Base linear mapping with inset/sliver per edge.
        sx = pad + inset_l * (1.0 - u) + (w - inset_r) * u
        sy = pad + inset_t * (1.0 - v) + (h - inset_b) * v

        # Perspective keystone + slight rotation.
        cu, cv = u - 0.5, v - 0.5
        sx += key_x * cu * cv * 4.0 - tilt * cv
        sy += key_y * cu * cv * 4.0 + tilt * cu

        # Global page arch/bow.
        sx += bow_x * (4.0 * cv * cv - 1.0) * 0.5
        sy += bow_y * (4.0 * cu * cu - 1.0) * 0.5

        # Local edge curl (like a notebook page curving toward the binding or lifted corner).
        if curl_side == "left":
            c = max(0.0, 1.0 - u / 0.35) ** 2
            sx -= curl_amp * c * (0.4 + 0.6 * v)
            sy += curl_amp * 0.55 * c * (v - 0.5)
        elif curl_side == "right":
            c = max(0.0, (u - 0.65) / 0.35) ** 2
            sx += curl_amp * c * (0.4 + 0.6 * (1.0 - v))
            sy -= curl_amp * 0.55 * c * (v - 0.5)
        elif curl_side == "top":
            c = max(0.0, 1.0 - v / 0.30) ** 2
            sy -= curl_amp * c * (0.4 + 0.6 * u)
            sx += curl_amp * 0.45 * c * (u - 0.5)
        else:
            c = max(0.0, (v - 0.70) / 0.30) ** 2
            sy += curl_amp * c * (0.4 + 0.6 * (1.0 - u))
            sx -= curl_amp * 0.45 * c * (u - 0.5)

        # Smooth 2D paper waviness.
        sx += w1_ax * math.sin(math.pi * u * w1_fx + w1_px) * math.cos(math.pi * v * w1_fy + w1_py)
        sy += w1_ay * math.sin(math.pi * v * w1_fy + w1_py) * math.cos(math.pi * u * w1_fx + w1_px)
        sx += w2_ax * math.sin(math.pi * u * w2_fx + w2_px) * math.sin(math.pi * v * w2_fy + w2_py)
        sy += w2_ay * math.cos(math.pi * v * w2_fy + w2_py) * math.sin(math.pi * u * w2_fx + w2_px)

        # Open-book 3D spine curvature: page plunges into the binding crease,
        # foreshortening horizontally and bowing top/bottom edges inward toward the spine.
        if spine in ("left", "both"):
            if u < 0.42:
                c = (1.0 - u / 0.42) ** 2.1
                sy += spine_pinch * c * (0.5 - v)
            if u < 0.30:
                c2 = (1.0 - u / 0.30) ** 2.3
                sx -= spine_compress * c2
            sx = max(sx, pad + 3.0)
        if spine in ("right", "both"):
            ru = 1.0 - u
            if ru < 0.42:
                c = (1.0 - ru / 0.42) ** 2.1
                sy += spine_pinch * c * (0.5 - v)
            if ru < 0.30:
                c2 = (1.0 - ru / 0.30) ** 2.3
                sx += spine_compress * c2
            sx = min(sx, pad + w - 3.0)
        return sx, sy

    xs = [round(i * w / gx) for i in range(gx + 1)]
    ys = [round(j * h / gy) for j in range(gy + 1)]
    verts = [[src_point(x / w, y / h) for x in xs] for y in ys]

    mesh = []
    for j in range(gy):
        for i in range(gx):
            box = (xs[i], ys[j], xs[i + 1], ys[j + 1])
            # Pillow quad order: upper-left, lower-left, lower-right, upper-right.
            quad = (*verts[j][i], *verts[j + 1][i], *verts[j + 1][i + 1], *verts[j][i + 1])
            mesh.append((box, quad))
    return mesh


def _desk_backdrop(size: tuple[int, int], rng: random.Random) -> Image.Image:
    """Load the configured desk photo (seeded crop/flip) or fall back to a muted desk tone."""
    path = bg_path()
    if path.is_file():
        try:
            with Image.open(path) as raw:
                bg = ImageOps.exif_transpose(raw).convert("RGB")
            if rng.random() < 0.5:
                bg = bg.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            if rng.random() < 0.5:
                bg = bg.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
            tw, th = size
            scale = max(tw / bg.width, th / bg.height) * rng.uniform(1.06, 1.22)
            nw, nh = max(tw, round(bg.width * scale)), max(th, round(bg.height * scale))
            bg = bg.resize((nw, nh), Image.Resampling.BICUBIC)
            ox = rng.randint(0, max(0, nw - tw))
            oy = rng.randint(0, max(0, nh - th))
            bg = bg.crop((ox, oy, ox + tw, oy + th))
            # Keep natural warm yellow-wood color (avoid looking pale or gray next to bright paper).
            bg = ImageEnhance.Color(bg).enhance(1.32)
            r, g, b = bg.split()
            r = r.point(lambda p: _clamp(p * 1.14 + 6))
            g = g.point(lambda p: _clamp(p * 1.05 + 3))
            b = b.point(lambda p: _clamp(p * 0.78))
            return Image.merge("RGB", (r, g, b))
        except Exception:
            pass
    desk_base = rng.randint(52, 118)
    desk = (
        _clamp(desk_base + rng.randint(-6, 14)),
        _clamp(desk_base + rng.randint(-10, 6)),
        _clamp(desk_base + rng.randint(-16, 4)),
    )
    return Image.new("RGB", size, desk)


def _scan(page: Image.Image, rng: random.Random, spine: str = "") -> Image.Image:
    """Simulate a full-color phone scan with non-planar paper bend, Magic Color, and camera artifacts."""
    w, h = page.size
    size = (w, h)
    pad = 84

    # Desk/table backdrop with a crisp surface and soft drop shadow cast by the paper (or thick book).
    canvas = _desk_backdrop((w + 2 * pad, h + 2 * pad), rng)
    shadow_mask = Image.new("L", canvas.size, 255)
    if spine:
        sh_dx = (rng.randint(6, 13) if spine == "left" else rng.randint(-13, -6) if spine == "right" else rng.randint(-5, 5))
        sh_dy = rng.randint(5, 11)
        sh_fill, sh_blur = rng.randint(82, 118), 11.5
    else:
        sh_dx, sh_dy = rng.randint(-4, 5), rng.randint(2, 8)
        sh_fill, sh_blur = rng.randint(115, 155), 7.5
    ImageDraw.Draw(shadow_mask).rectangle(
        (pad - 6 + sh_dx, pad - 6 + sh_dy, pad + w + 6 + sh_dx, pad + h + 6 + sh_dy),
        fill=sh_fill,
    )
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(sh_blur))
    canvas = ImageChops.multiply(canvas, shadow_mask.convert("RGB"))
    # Apply Magic Color enhancement to the paper before compositing so the wood desk keeps its warm tone.
    canvas.paste(page.point(_MAGIC_LUT), (pad, pad))

    # Non-planar 3D paper bend + curl + waviness + residual perspective.
    mesh = _bend_mesh(w, h, pad, rng, spine=spine)
    enhanced = canvas.transform(
        size,
        Image.Transform.MESH,
        mesh,
        resample=Image.Resampling.BICUBIC,
    )

    # Subtle phone-lens chromatic aberration (tiny R/B lateral shift).
    r, g, b = enhanced.split()
    dx = rng.choice((-1, 1))
    r_shifted = ImageChops.offset(r, dx, 0)
    b_shifted = ImageChops.offset(b, -dx, 0)
    enhanced = Image.merge("RGB", (
        Image.blend(r, r_shifted, 0.35),
        g,
        Image.blend(b, b_shifted, 0.35),
    ))

    # Optical softness + aggressive phone-scanner ISP sharpening (gives real scan edge crunch).
    enhanced = enhanced.filter(ImageFilter.GaussianBlur(0.55))
    enhanced = enhanced.filter(ImageFilter.UnsharpMask(radius=1.5, percent=95, threshold=3))

    # Seeded CMOS sensor noise: correlated luma grain + coarser chroma speckle.
    luma = Image.frombytes("L", size, rng.randbytes(w * h))
    luma = luma.filter(ImageFilter.GaussianBlur(0.65))
    luma = luma.point(lambda p: round(128 + (p - 127.5) * 0.11))
    cw, ch = max(1, w // 4), max(1, h // 4)
    chroma_bands = []
    for _ in range(3):
        band = Image.frombytes("L", (cw, ch), rng.randbytes(cw * ch))
        band = band.resize(size, Image.Resampling.BILINEAR)
        band = band.point(lambda p: round(128 + (p - 127.5) * 0.055))
        chroma_bands.append(ImageChops.add(luma, band, offset=-128))
    noise = Image.merge("RGB", tuple(chroma_bands))
    textured = ImageChops.add(enhanced, noise, offset=-128)

    # Blown-out pure white paper highlights stay clean, while shadows/edges keep sensor noise.
    highlight_mask = enhanced.convert("L").point(lambda p: 255 if p >= 253 else 0)
    return Image.composite(enhanced, textured, highlight_mask)


def scan_pdf(data: bytes, seed: str = "", book_spine: str = "") -> bytes:
    """Rasterize a PDF via pdftoppm and apply the full-color phone-scan finish to every page."""
    spine = _normalize_spine(book_spine)
    if not shutil.which("pdftoppm"):
        return data
    rng = random.Random(seed or hashlib.sha256(data).hexdigest()[:16])
    with tempfile.TemporaryDirectory(prefix="rubikon-scan-") as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(data)
        prefix = Path(tmp) / "page"
        proc = subprocess.run(
            ["pdftoppm", "-png", "-r", str(DPI), str(src), str(prefix)],
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return data
        rendered = sorted(Path(tmp).glob("page-*.png"),
                          key=lambda p: int(p.stem.rsplit("-", 1)[1]))
        if not rendered:
            return data
        pages: list[Image.Image] = []
        for path in rendered:
            with Image.open(path) as img:
                rgb = img.convert("RGB")
            lighting = _paper(rng, rgb.size, spine=spine)
            lit = ImageChops.multiply(rgb, lighting)
            pages.append(_scan(lit, rng, spine=spine))
        out = io.BytesIO()
        pages[0].save(out, "PDF", resolution=DPI, quality=78,
                      save_all=True, append_images=pages[1:])
        return out.getvalue()


def render_pdf(text: str, out_path: Path, seed: str = "", cfg: dict | None = None,
               book_spine: str = "") -> int:
    """Render [text] as a handwritten, scan-style page set; returns the page count."""
    spine = _normalize_spine(book_spine)
    body = (text or "").strip()
    if not body:
        raise HandwritingError("The submission is empty.", "empty")
    fonts = _fonts(cfg)
    rng = random.Random(seed or body[:64])
    space = fonts[0][0].getlength(" ")
    pending = _wrap(fonts, body[:40000], PAGE[0] - 2 * MARGIN_X, space, rng)

    pages: list[Image.Image] = []
    while pending and len(pages) < MAX_PAGES:
        page = _paper(rng, spine=spine)
        pending = _write_page(page, pending, space, rng)
        pages.append(_scan(page, rng, spine=spine))
    if not pages:
        raise HandwritingError("Nothing could be rendered.", "empty")

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    first, rest = pages[0], pages[1:]
    first.save(out_path, "PDF", resolution=DPI, quality=78, save_all=True, append_images=rest)
    return len(pages)


def _line_mask(fonts, text, rng):
    """Draw one line at native resolution, retaining its baseline for placement."""
    space = fonts[0][0].getlength(" ")
    lines = _wrap(fonts, text, 6000, space, rng)
    if len(lines) != 1 or not lines[0]:
        raise HandwritingError("Use one short line per placement.", "bad_placement")
    canvas = Image.new("L", (6200, 200), 255)
    drift = _baseline(rng)
    x = 80
    for word in lines[0]:
        for glyph in word.runs:
            mask, ox, oy = _glyph_mask(glyph, rng)
            y = 100 + round(drift[min(round(x), len(drift) - 1)] + glyph.dy)
            canvas.paste(0, (round(x) - ox, y - oy), mask)
            x += glyph.advance
        x += space
    canvas = canvas.point(lambda p: 255 if p >= 160 else 0, mode="1")
    bounds = ImageChops.invert(canvas.convert("L")).getbbox()
    if not bounds:
        raise HandwritingError("No visible ink for this line.", "bad_placement")
    return canvas.crop(bounds), bounds[3] - 100


def write_on_pdf(data: bytes, placements: list[dict], seed: str, cfg: dict,
                 book_spine: str = "") -> bytes:
    """Overlay transparent ink stencils. Coordinates are relative to the visible crop."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject

    spine = _normalize_spine(book_spine)

    if not placements or len(placements) > 300:
        raise HandwritingError("Supply 1 to 300 worksheet lines.", "bad_placement")
    fonts = _fonts(cfg)
    rng = random.Random(seed)
    writer = PdfWriter()
    writer.append(io.BytesIO(data))
    streams = {}
    for i, line in enumerate(placements, 1):
        error = HandwritingError(f"Check page, text and fit of worksheet line {i}.", "bad_placement")
        number = line.get("page")
        text = line.get("text")
        if type(number) is not int or not 1 <= number <= len(writer.pages):
            raise error
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            raise error
        values = [line.get("x"), line.get("y"), line.get("width"), line.get("size", 14)]
        if not all(type(v) in (int, float) and 0 <= v <= 20000 and math.isfinite(v) for v in values):
            raise error
        x, y, width, size = values
        page = writer.pages[number - 1]
        if page.rotation:
            page.transfer_rotation_to_content()
        box = page.cropbox
        mask, descent = _line_mask(fonts, text, rng)
        scale = size / FONT_PX
        w, h = mask.width * scale, mask.height * scale
        bottom = y + descent * scale
        if (not 10 <= size <= 36 or w > width or x + w > float(box.width)
                or bottom > float(box.height) or bottom < h):
            raise error
        left = float(box.left) + x
        low = float(box.top) - bottom
        # A PDF image mask paints only zero bits, leaving the printed form intact.
        streams.setdefault(number, []).append(
            f"q 0.14 g {w:.4f} 0 0 {h:.4f} {left:.4f} {low:.4f} cm\n"
            f"BI /W {mask.width} /H {mask.height} /IM true /BPC 1 /F /AHx ID\n"
            f"{mask.tobytes().hex()}>\nEI Q\n")
    for number, commands in streams.items():
        page = writer.pages[number - 1]
        original = page.get_contents()
        stream = DecodedStreamObject()
        stream.set_data(b"q\n" + (original.get_data() if original is not None else b"") +
                        b"\nQ\n" + "".join(commands).encode("ascii"))
        page.replace_contents(stream.flate_encode())
    out = io.BytesIO()
    writer.write(out)
    return scan_pdf(out.getvalue(), seed=seed, book_spine=spine)
