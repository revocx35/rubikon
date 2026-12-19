"""Handwriting rendering: turn submission text into a page image that looks like a photo of paper.

The agent sets `paper` on a submission when the homework is one a teacher expects written by hand. The text is
drawn with the owner's own handwriting font over generated paper, then pushed through the effects a phone photo
of a sheet has: uneven light, grain, a small tilt, softness and JPEG. Nothing here touches the solver.

Settings accepts multiple handwriting fonts. Without one, paper rendering is refused.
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
from PIL import Image, ImageDraw, ImageFilter, ImageFont

DPI = 150
PAGE = (1240, 1754)          # A4 at 150 dpi
MARGIN_X = 105
MARGIN_TOP = 140
MARGIN_BOTTOM = 150
FONT_PX = 40
LINE_H = 68
INK = (26, 31, 58)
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


def _fonts(cfg):
    with _font_lock:
        fonts = [_load(p.read_bytes()) for p in _paths(cfg).values()]
    if not fonts:
        raise HandwritingError("Upload a handwriting font first.", "no_font")
    return fonts


def _paper(rng: random.Random) -> Image.Image:
    base = Image.new("RGB", PAGE, (247, 245, 238))
    noise = Image.effect_noise(PAGE, 9).convert("L")
    base = Image.blend(base, Image.merge("RGB", (noise, noise, noise)), 0.06)
    draw = ImageDraw.Draw(base)
    for _ in range(90):
        x, y = rng.randrange(PAGE[0]), rng.randrange(PAGE[1])
        draw.point((x, y), fill=(236, 232, 222))
    return base


@dataclass
class Word:
    runs: list[tuple[str, ImageFont.FreeTypeFont, float]]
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
            if len(fonts) == 1 and len(word) < 128 and primary.getlength(word) <= width:
                # Keep kerning and ligatures for existing single-font setups.
                size = primary.getlength(word)
                runs.append((word, primary, size))
            else:
                for char in word:
                    choices = [font for font, cmap in fonts if ord(char) in cmap]
                    font = rng.choice(choices) if choices else primary
                    advance = font.getlength(char)
                    if runs and size + advance > width:
                        if line:
                            lines.append(line)
                        lines.append([Word(runs, size)])
                        line, used, runs, size = [], 0.0, [], 0.0
                    runs.append((char, font, advance))
                    size += advance
            if line and used + size > width:
                lines.append(line)
                line, used = [], 0.0
            line.append(Word(runs, size))
            used += size + space
        lines.append(line)
    return lines


def _write_page(page: Image.Image, lines: list[list[Word]], space: float, rng: random.Random):
    """Draw on a shared baseline, then rotate each word as a unit."""
    y = MARGIN_TOP
    for index, line in enumerate(lines):
        if y + LINE_H > PAGE[1] - MARGIN_BOTTOM:
            return lines[index:]
        x = MARGIN_X + rng.uniform(-2, 2)
        for word in line:
            jitter = rng.uniform(-1.6, 1.6)
            ink = tuple(max(0, min(255, c + rng.randint(-9, 9))) for c in INK)
            patch = Image.new("RGBA", (int(word.width) + 24, LINE_H + 20))
            draw = ImageDraw.Draw(patch)
            cursor = 10.0
            for text, font, advance in word.runs:
                draw.text((cursor, FONT_PX + 6), text, font=font, anchor="ls", fill=(*ink, 232))
                cursor += advance
            rotated = patch.rotate(jitter, resample=Image.Resampling.BICUBIC, expand=True)
            page.paste(rotated, (int(x - 10), int(y - 4 - rng.uniform(0, 1.8))), rotated)
            x += word.width + space
        y += LINE_H
    return []


def _photograph(page: Image.Image, rng: random.Random) -> Image.Image:
    """Light falloff, grain, a small rotation and softness — the camera, not the pen."""
    light = Image.new("L", PAGE, 255)
    ldraw = ImageDraw.Draw(light)
    ldraw.ellipse((-PAGE[0] * 0.25, -PAGE[1] * 0.2, PAGE[0] * 1.15, PAGE[1] * 0.9), fill=255)
    ldraw.ellipse((PAGE[0] * 0.05, PAGE[1] * 0.05, PAGE[0] * 0.95, PAGE[1] * 0.95), fill=232)
    page = Image.composite(page, Image.new("RGB", PAGE, (196, 192, 184)), light.point(lambda v: v))

    noise = Image.effect_noise(PAGE, 6).convert("L")
    page = Image.blend(page, Image.merge("RGB", (noise, noise, noise)), 0.045)
    page = page.rotate(rng.uniform(-0.9, 0.9), resample=Image.Resampling.BICUBIC, expand=False, fillcolor=(240, 238, 231))
    return page.filter(ImageFilter.GaussianBlur(0.45))


def _jpeg_round_trip(page: Image.Image, rng: random.Random) -> Image.Image:
    buf = io.BytesIO()
    page.save(buf, "JPEG", quality=rng.randint(62, 74), optimize=True)
    data = buf.getvalue()
    return Image.open(io.BytesIO(data)).convert("RGB")


def render_pdf(text: str, out_path: Path, seed: str = "", cfg: dict | None = None) -> int:
    """Render [text] as a handwritten, photographed page set; returns the page count."""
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
        pages.append(_photograph(page, rng))
    if not pages:
        raise HandwritingError("Nothing could be rendered.", "empty")

    pages = [_jpeg_round_trip(p, rng) for p in pages]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    first, rest = pages[0], pages[1:]
    first.save(out_path, "PDF", resolution=DPI, save_all=True, append_images=rest)
    return len(pages)
