"""Certify visible, plain monospace lines inside the isolated PDF worker."""

from collections import Counter
import pymupdf as fitz


def verified_monospace_lines(page, native_text):
    if (
        page.rotation
        or page.first_annot
        or page.first_widget
        or page.get_links()
        or page.rect.width > 1600
        or page.rect.height > 2000
    ):
        return []
    paints = page.get_bboxlog()
    if not paints or len(paints) > 180 or any(kind != "fill-text" for kind, _ in paints):
        return []
    fonts = page.get_fonts()
    courier = [f for f in fonts if f[3] == "Courier"]
    if (
        len(courier) != 1
        or courier[0][1:4] != ("n/a", "Type1", "Courier")
        or courier[0][5] != "WinAnsiEncoding"
    ):
        return []
    traces = page.get_texttrace()
    if len(traces) > 180 or sum(len(run["chars"]) for run in traces) > 12000:
        return []
    plain_font = fitz.Font("cour")
    verified = []
    for run in traces:
        chars = run["chars"]
        if (
            run["font"] != "Courier"
            or run["type"] != 0
            or run["opacity"] != 1
            or run["dir"] != (1, 0)
            or run["color"] != (0, 0, 0)
            or not 5 <= run["size"] <= 24
            or not 1 <= len(chars) <= 180
            or any(not 32 <= cp <= 126 or plain_font.has_glyph(cp) != gid for cp, gid, _, _ in chars)
        ):
            continue
        line = "".join(chr(cp) for cp, *_ in chars)
        box = fitz.Rect(run["bbox"])
        if (
            not line.strip()
            or box.is_empty
            or not page.rect.contains(box)
            or sum(box.intersects(fitz.Rect(bounds)) for _, bounds in paints) != 1
        ):
            continue
        # Replay native font instructions independently. Invisible text, an
        # overlay or a substituted character cannot certify its reported text.
        options = dict(clip=box, matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY, alpha=False)
        with fitz.open() as scratch:
            clean = scratch.new_page(width=page.rect.width, height=page.rect.height)
            clean.insert_text(chars[0][2], line, fontname="cour", fontsize=run["size"], color=(0, 0, 0))
            actual = page.get_pixmap(**options).samples
            if actual == clean.get_pixmap(**options).samples and min(actual, default=255) < 200:
                verified.append(line.rstrip())
    # A repeated line is eligible only when every native occurrence was actually painted.
    printed = Counter(verified)
    native = Counter(line.rstrip() for line in native_text.splitlines())
    return [line for line in printed if native[line] == printed[line]]
