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
