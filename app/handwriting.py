"""Render text in uploaded handwriting fonts with a grayscale flatbed scan finish.

Settings accepts multiple fonts. Without one, paper rendering is refused.
"""
from __future__ import annotations

import hashlib
import io
import os
import random
import re
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from fontTools.ttLib import TTFont
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

DPI = 150
PAGE = (1240, 1754)          # A4 at 150 dpi
MARGIN_X = 105
MARGIN_TOP = 140
MARGIN_BOTTOM = 150
FONT_PX = 40
LINE_H = 68
INK = 40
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


def _paper(rng: random.Random) -> Image.Image:
    """Low-frequency paper shading, slightly darker towards the scan bed's foot."""
    field = Image.new("L", (9, 12))
    field.putdata([round(242 - 4 * y / 11 + rng.uniform(-2, 2))
                   for y in range(12) for _ in range(9)])
    return field.resize(PAGE, Image.Resampling.BICUBIC)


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
    y = MARGIN_TOP
    for index, line in enumerate(lines):
        if y + LINE_H > PAGE[1] - MARGIN_BOTTOM:
            return lines[index:]
        baseline = _baseline(rng)
        x = MARGIN_X + rng.uniform(-2, 2)
        for word in line:
            ink = INK + rng.randint(-9, 9)
            for glyph in word.runs:
                mask, ox, oy = _glyph_mask(glyph, rng)
                drift = baseline[min(round(x + glyph.advance / 2), PAGE[0] - 1)]
                page.paste(ink, (round(x) - ox, y + FONT_PX + round(drift + glyph.dy) - oy), mask)
                x += glyph.advance
            x += space
        y += LINE_H
    return []


def _scan(page: Image.Image, rng: random.Random) -> Image.Image:
    """Place a slightly skewed sheet on a white bed and add correlated sensor grain."""
    w, h = PAGE
    sheet = page.resize((w - 44, h - 52), Image.Resampling.LANCZOS)
    # A narrow lip at the leading edge, not a radial camera vignette.
    draw = ImageDraw.Draw(sheet)
    draw.line((0, 0, sheet.width - 1, 0), fill=rng.randint(175, 205))
    draw.line((0, 1, sheet.width - 1, 1), fill=249)
    bed = Image.new("L", PAGE, 255)
    bed.paste(sheet, (rng.randint(22, 29), rng.randint(12, 17)))
    bed = bed.rotate(rng.uniform(-0.24, 0.24), resample=Image.Resampling.BICUBIC, fillcolor=255)

    # Use the homework RNG, not Pillow's unseeded effect_noise. The grain is
    # correlated across adjacent pixels but disappears on the white surround.
    noise = Image.frombytes("L", PAGE, rng.randbytes(w * h))
    noise = noise.filter(ImageFilter.GaussianBlur(0.74))
    noise = noise.point(lambda p: 128 + (p - 127.5) * 0.095)
    textured = ImageChops.add(bed, noise, offset=-128)
    return Image.composite(bed, textured, bed.point(lambda p: 255 if p == 255 else 0))


def render_pdf(text: str, out_path: Path, seed: str = "", cfg: dict | None = None) -> int:
    """Render [text] as a handwritten, scan-style page set; returns the page count."""
    body = (text or "").strip()
    if not body:
        raise HandwritingError("The submission is empty.", "empty")
    fonts = _fonts(cfg)
    rng = random.Random(seed or body[:64])
    space = fonts[0][0].getlength(" ")
    pending = _wrap(fonts, body[:40000], PAGE[0] - 2 * MARGIN_X, space, rng)

    pages: list[Image.Image] = []
    while pending and len(pages) < MAX_PAGES:
        page = _paper(rng)
        pending = _write_page(page, pending, space, rng)
        pages.append(_scan(page, rng))
    if not pages:
        raise HandwritingError("Nothing could be rendered.", "empty")

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    first, rest = pages[0], pages[1:]
    first.save(out_path, "PDF", resolution=DPI, quality=97, save_all=True, append_images=rest)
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


def write_on_pdf(data: bytes, placements: list[dict], seed: str, cfg: dict) -> bytes:
    """Overlay transparent ink stencils. Coordinates are relative to the visible crop."""
    import math
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject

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
    return out.getvalue()
