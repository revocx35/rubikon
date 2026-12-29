import random
from pathlib import Path

import pytest

from app import handwriting as hw


@pytest.fixture
def samples(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    paths = sorted(Path("/usr/share/fonts/truetype").rglob("*.ttf"))
    if len(paths) < 2:
        pytest.skip("Need two sample fonts")
    return [p.read_bytes() for p in paths[:2]]


def test_manage_fonts(client, samples):
    url = "/api/settings/handwriting"
    hw.font_dir().mkdir()
    hw.font_path().write_bytes(samples[0])  # pre-upgrade upload
    files = [("file", ("second.ttf", samples[1])), ("file", ("copy.ttf", samples[0]))]
    assert client.post(url, files=files + [("file", ("bad.ttf", b"bad"))]).status_code == 400
    assert list(hw.font_dir().iterdir()) == [hw.font_path()]
    result = client.post(url, files=files).json()
    fonts = result["handwriting_fonts"]
    assert [f["name"] for f in fonts] == ["handwriting.ttf", "second.ttf"]
    assert client.get("/api/settings").json()["handwriting_fonts"] == fonts
    assert client.delete(url, params={"font_id": "../invalid"}).status_code == 400
    remaining = client.delete(url, params={"font_id": fonts[0]["id"]}).json()
    assert remaining["handwriting_fonts"] == fonts[1:]
    assert remaining["handwriting_available"]
    assert not client.delete(url).json()["handwriting_available"]


def test_mixed_letters_are_seeded(samples, tmp_path, monkeypatch):
    from io import BytesIO
    from fontTools.ttLib import TTFont
    from pypdf import PdfReader

    # Only the second font can draw Ş.
    buf = BytesIO()
    with TTFont(BytesIO(samples[0])) as face:
        for table in face["cmap"].tables:
            table.cmap.pop(ord("Ş"), None)
        face.save(buf)
    hw.save_font(buf.getvalue())
    hw.save_font(samples[1])
    seen = []
    draw = hw.ImageDraw.ImageDraw.text

    def record(self, xy, text, **kwargs):
        seen.append((text, kwargs["font"].getname()))
        return draw(self, xy, text, **kwargs)

    monkeypatch.setattr(hw.ImageDraw.ImageDraw, "text", record)
    output = tmp_path / "paper.pdf"
    text = "a" * 80 + "Ş" * 16
    hw.render_pdf(text, output, seed="same")
    assert len(PdfReader(output).pages) == 1
    assert [char for char, _ in seen] == list(text)
    assert len({font for char, font in seen if char == "a"}) == 2
    assert {font for char, font in seen if char == "Ş"} == {hw.ImageFont.truetype(BytesIO(samples[1]), 40).getname()}
    first = seen.copy()
    seen.clear()
    hw.render_pdf(text, output, seed="same")
    assert seen == first


def test_single_font_varies_repeated_glyphs_and_wraps(samples):
    fonts = [hw._load(samples[0])]
    text = "a" * 45
    lines = hw._wrap(fonts, text, 150, 10, random.Random(12))
    assert all(sum(w.width for w in line) + 10 * (len(line) - 1) <= 150 for line in lines)
    glyphs = [g for line in lines for word in line for g in word.runs]
    assert len(glyphs) == len(text)
    assert len({g.advance for g in glyphs}) > 1
    assert len({hw._glyph_mask(g, random.Random(i))[0].tobytes() for i, g in enumerate(glyphs)}) > 1
    assert lines == hw._wrap(fonts, text, 150, 10, random.Random(12))


def test_baseline_is_smooth_bounded_and_seeded():
    curve = hw._baseline(random.Random(42))
    assert curve == hw._baseline(random.Random(42))
    assert curve != hw._baseline(random.Random(43))
    assert len(curve) == hw.PAGE[0]
    assert max(curve) - min(curve) > 3
    assert max(map(abs, curve)) <= 5
    assert max(abs(a - b) for a, b in zip(curve, curve[1:])) < 0.08


def test_phone_scan_pages_match_color_profile(samples, tmp_path):
    from PIL import ImageChops, ImageStat
    from pypdf import PdfReader

    hw.save_font(samples[0])
    path = tmp_path / "scan.pdf"
    text = "İstanbul, çiçek, ışık, öğle, Şişli.\n" * 25

    def render():
        assert hw.render_pdf(text, path, seed="scan") == 2
        images = []
        for page in PdfReader(path).pages:
            image = page.images[0].image
            assert image is not None
            images.append(image)
        return images

    pages = render()
    for page in pages:
        assert page.mode == "RGB"
        assert page.size == hw.PAGE
        # Full color (not grayscale): RGB channels diverge across the scan.
        r, g, b = page.split()
        assert ImageStat.Stat(ImageChops.difference(r, b)).mean[0] > 0.5
        # Crisp dark ink in the text region.
        ink_region = page.crop((90, 120, 800, 220)).convert("L")
        assert ink_region.getextrema()[0] < 90
        # Bright phone-scanned paper background in an unprinted margin strip.
        paper = ImageStat.Stat(page.crop((48, 650, 95, 850)))
        assert all(232 < ch < 255 for ch in paper.mean)
        assert max(paper.stddev) < 8
    assert pages[0].crop((800, 500, 900, 600)).tobytes() != pages[1].crop((800, 500, 900, 600)).tobytes()
    assert [p.tobytes() for p in pages] == [p.tobytes() for p in render()]

    # A configured desk background image next to the DB is used for the border backdrop.
    from PIL import Image
    Image.new("RGB", (200, 300), (140, 95, 55)).save(hw.bg_path(), "JPEG")
    with_bg = render()
    assert with_bg[0].tobytes() != pages[0].tobytes()
    assert [p.tobytes() for p in with_bg] == [p.tobytes() for p in render()]

    # book_spine hides the desk backdrop along the binding side ("left" or "right").
    Image.new("RGB", (200, 300), (20, 180, 20)).save(hw.bg_path(), "JPEG")
    hw.render_pdf("Book page test.", path, seed="spine-check", book_spine="left")
    left_img = PdfReader(path).pages[0].images[0].image
    lr, lg, lb = ImageStat.Stat(left_img.crop((0, 300, 8, 1400))).mean
    assert lr > 100 and lb > 100 and lg - lr < 25  # paper + gutter shadow, never the green desk
    hw.render_pdf("Book page test.", path, seed="spine-check", book_spine="right")
    right_img = PdfReader(path).pages[0].images[0].image
    rr, rg, rb = ImageStat.Stat(right_img.crop((hw.PAGE[0] - 8, 300, hw.PAGE[0], 1400))).mean
    assert rr > 100 and rb > 100 and rg - rr < 25
    with pytest.raises(hw.HandwritingError):
        hw.render_pdf("Book page test.", path, seed="spine-check", book_spine="top")


def _small_and_high(data: bytes) -> bytes:
    """The same face drawn at half size and lifted 0.3 em, like the owner's uploaded handwriting font."""
    from io import BytesIO
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.ttLib import TTFont

    with TTFont(BytesIO(data)) as face:
        upem, glyf, glyphs = face["head"].unitsPerEm, face["glyf"], face.getGlyphSet()
        for name in face.getGlyphOrder():
            rec = DecomposingRecordingPen(glyphs)
            glyphs[name].draw(rec)
            pen = TTGlyphPen(None)
            rec.replay(TransformPen(pen, (0.5, 0, 0, 0.5, 0, 0.3 * upem)))
            glyf[name] = pen.glyph()
        buf = BytesIO()
        face.save(buf)
        return buf.getvalue()


def test_faces_are_normalised_to_one_size_and_baseline(samples):
    ref_font, _ = hw._load(samples[0])
    odd = _small_and_high(samples[0])
    font, _ = hw._load(odd)
    h, bottom = hw._ink(font)
    assert h < hw._ink(ref_font)[0] * 0.7 and bottom < -5    # small and floating before the fix
    for data, face in ((odd, font), (samples[0], ref_font)):
        scaled, dy = hw._normalise(data, face)
        h, bottom = hw._ink(scaled)
        assert abs(h - hw.X_HEIGHT) <= 2 and abs(bottom + dy) <= 1


def test_render_uses_normalised_faces(samples):
    hw.save_font(samples[0])
    hw.save_font(_small_and_high(samples[0]))
    fonts = hw._fonts(None)
    assert len(fonts) == 2 and all(len(f) == 4 for f in fonts)
    for font, _, dy, stroke in fonts:
        h, bottom = hw._ink(font)
        assert abs(h - hw.X_HEIGHT) <= 2 and abs(bottom + dy + stroke) <= 1
    assert max(dy for _, _, dy, _ in fonts) > 10                # the lifted face is pulled down


def test_lighter_faces_are_stroked_to_the_boldest(monkeypatch):
    root = Path("/usr/share/fonts/truetype")
    pair = [next(root.rglob(name), None) for name in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")]
    if not all(pair):
        pair = [next(root.rglob(name), None) for name in ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf")]
    if not all(pair):
        pytest.skip("Need a regular and a bold face")
    monkeypatch.setattr(hw, "_paths", lambda cfg=None: dict(enumerate(pair)))
    light, bold = hw._fonts(None)
    pens = [hw._pen_width(p.read_bytes(), f[0].size) for p, f in zip(pair, (light, bold))]
    assert pens[1] - pens[0] > 0.5
    assert bold[3] == 0 and light[3] == pytest.approx((pens[1] - pens[0]) / 2)

    def ink(face, stroke):
        glyph = hw.Glyph("l", face[0], 1.0, 10, face[2], stroke)
        mask = hw._glyph_mask(glyph, random.Random(1))[0]
        return sum(i * n for i, n in enumerate(mask.histogram()))

    target = ink(bold, 0.0)
    assert abs(ink(light, light[3]) - target) < abs(ink(light, 0.0) - target) / 2

    # One face alone keeps its own weight.
    monkeypatch.setattr(hw, "_paths", lambda cfg=None: {"original": pair[0]})
    assert hw._fonts(None)[0][3] == 0
