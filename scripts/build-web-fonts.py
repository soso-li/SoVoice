"""Build the web fonts: content-addressed files and Chinese faces split by character.

Usage: python scripts/build-web-fonts.py <source-dir>

<source-dir> holds the full WOFF2 faces (SourceHanSansCN-*, SourceHanSerifCN-*,
SourceSans3-*, SourceSerif4-*), for example the files this script replaced:
`git show 977815d6:src/sovoice/web/static/fonts/<name>.woff2`. Requires fontTools
with brotli. Glyphs are copied unchanged; only how they are split and named changes.

Each Chinese face becomes slices: the 3,755 most common characters (GB2312 level 1)
with punctuation, the next 3,008 (level 2), then the rest in code point ranges.
Browsers fetch only the slices a page uses. Every file name carries its content hash,
so the Hub can let browsers keep fonts for a year. Slices are Modified Versions under
the SIL Open Font License, so their internal names drop the Reserved Font Name
"Source"; the copyright, trademark and license records stay as published.
"""
from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import sys

from fontTools import subset
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/sovoice/web/static"
FONTS = STATIC / "fonts"
PAGES = [STATIC / "index.html", STATIC / "voice-studio.html"]
RANGE_SLICE_SIZE = 2000
HASHED = re.compile(r"[A-Za-z0-9-]+(\.[a-z0-9]+)?\.[0-9a-f]{10}\.(woff2|css)")

LATIN = [
    ("SourceSans3", "SourceSans3-Regular", 400, "normal"),
    ("SourceSans3", "SourceSans3-Bold", 700, "normal"),
    ("SourceSans3", "SourceSans3-It", 400, "italic"),
    ("SourceSans3", "SourceSans3-BoldIt", 700, "italic"),
    ("SourceSerif4", "SourceSerif4-Regular", 400, "normal"),
    ("SourceSerif4", "SourceSerif4-Bold", 700, "normal"),
    ("SourceSerif4", "SourceSerif4-It", 400, "italic"),
    ("SourceSerif4", "SourceSerif4-BoldIt", 700, "italic"),
]
CHINESE = [
    ("SourceHanSansCN", "SourceHanSansCN-Regular", 400),
    ("SourceHanSansCN", "SourceHanSansCN-Bold", 700),
    ("SourceHanSerifCN", "SourceHanSerifCN-Regular", 400),
    ("SourceHanSerifCN", "SourceHanSerifCN-Bold", 700),
]


def gb2312_level(first_row: int, last_row: int) -> list[int]:
    characters = []
    for row in range(first_row, last_row + 1):
        for cell in range(0xA1, 0xFF):
            try:
                characters.append(ord(bytes([row, cell]).decode("gb2312")))
            except UnicodeDecodeError:
                continue
    return characters


PUNCTUATION = [
    0x00B7,
    *range(0x2000, 0x2070),
    *range(0x3000, 0x3040),
    *range(0xFF00, 0xFFF0),
]
COMMON = sorted(set(PUNCTUATION) | set(gb2312_level(0xB0, 0xD7)))
NEXT = sorted(set(gb2312_level(0xD8, 0xF7)) - set(COMMON))


def unicode_range(code_points: list[int]) -> str:
    runs: list[list[int]] = []
    for code_point in code_points:
        if runs and code_point == runs[-1][1] + 1:
            runs[-1][1] = code_point
        else:
            runs.append([code_point, code_point])
    return ", ".join(
        f"U+{start:X}" if start == end else f"U+{start:X}-{end:X}" for start, end in runs
    )


def write_hashed(stem: str, data: bytes, suffix: str) -> str:
    name = f"{stem}.{sha256(data).hexdigest()[:10]}.{suffix}"
    (FONTS / name).write_bytes(data)
    return name


RENAMED_NAME_IDS = {1, 3, 4, 6, 16, 17, 18, 20, 21, 22}


def without_reserved_name(text: str) -> str:
    return text.replace("Source Han", "SoVoice Han").replace("SourceHan", "SoVoiceHan").replace("思源", "SoVoice ")


def rename(font: TTFont) -> None:
    for record in font["name"].names:
        if record.nameID in RENAMED_NAME_IDS:
            record.string = without_reserved_name(record.toUnicode())
    cff = font["CFF "].cff
    cff.fontNames = [without_reserved_name(name) for name in cff.fontNames]
    top = cff.topDictIndex[0]
    for attribute in ("FullName", "FamilyName"):
        if hasattr(top, attribute):
            setattr(top, attribute, without_reserved_name(getattr(top, attribute)))
    for sub in getattr(top, "FDArray", []):
        if hasattr(sub, "FontName"):
            sub.FontName = without_reserved_name(sub.FontName)


def subset_woff2(source: bytes, code_points: list[int]) -> bytes:
    options = subset.Options()
    options.flavor = "woff2"
    options.layout_features = ["*"]
    options.name_IDs = ["*"]
    options.name_languages = ["*"]
    options.notdef_outline = True
    options.glyph_names = False
    font = TTFont(BytesIO(source), recalcTimestamp=False)
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=code_points)
    subsetter.subset(font)
    rename(font)
    output = BytesIO()
    font.flavor = "woff2"
    font.save(output)
    return output.getvalue()


def face(family: str, url: str, weight: int, style: str, ranges: str | None = None) -> str:
    lines = [
        "@font-face {",
        f'  font-family: "{family}";',
        f'  src: url("./{url}") format("woff2");',
        f"  font-weight: {weight};",
        f"  font-style: {style};",
        "  font-display: swap;",
    ]
    if ranges:
        lines.append(f"  unicode-range: {ranges};")
    return "\n".join([*lines, "}"])


def main(source_dir: Path) -> None:
    for old in FONTS.iterdir():
        if HASHED.fullmatch(old.name):
            old.unlink()
    rules = ["/* Generated by scripts/build-web-fonts.py; do not edit. */"]
    for family, stem, weight, style in LATIN:
        data = (source_dir / f"{stem}.woff2").read_bytes()
        rules.append(face(family, write_hashed(stem, data, "woff2"), weight, style))
    for family, stem, weight in CHINESE:
        compressed = (source_dir / f"{stem}.woff2").read_bytes()
        font = TTFont(BytesIO(compressed), recalcTimestamp=False)
        available = set(font.getBestCmap())
        font.flavor = None
        plain = BytesIO()
        font.save(plain)
        source = plain.getvalue()
        frequent = [code_point for code_point in COMMON if code_point in available]
        following = [code_point for code_point in NEXT if code_point in available]
        rest = sorted(available - set(frequent) - set(following))
        derived = without_reserved_name(stem)
        # Overlapping ranges are tried last-declared first, so the code point ranges come
        # before the frequency slices that take precedence for the characters they hold.
        for index in range(0, len(rest), RANGE_SLICE_SIZE):
            chunk = rest[index:index + RANGE_SLICE_SIZE]
            name = write_hashed(f"{derived}.r{index // RANGE_SLICE_SIZE + 1:02d}", subset_woff2(source, chunk), "woff2")
            rules.append(face(family, name, weight, "normal", f"U+{chunk[0]:X}-{chunk[-1]:X}"))
            print(name, len(chunk), flush=True)
        for label, code_points in (("b", following), ("a", frequent)):
            name = write_hashed(f"{derived}.{label}", subset_woff2(source, code_points), "woff2")
            rules.append(face(family, name, weight, "normal", unicode_range(code_points)))
            print(name, len(code_points), flush=True)
    stylesheet = write_hashed("fonts", ("\n\n".join(rules) + "\n").encode("utf-8"), "css")
    for page in PAGES:
        text = page.read_text(encoding="utf-8")
        updated = re.sub(r"/static/fonts/fonts\.[0-9a-f]+\.css", f"/static/fonts/{stylesheet}", text)
        page.write_text(updated, encoding="utf-8")
    print(stylesheet)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
