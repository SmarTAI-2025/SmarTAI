"""Bounded PDF evidence operations for the isolated worker, without app imports."""
from __future__ import annotations

import base64
import json
import math
import re
import sys
import unicodedata

import pymupdf as fitz

if __package__:
    from . import image_evidence_worker
    from .pdf_program_text import verified_monospace_lines
    from .pdf_render_limits import MAX_RENDER_PIXELS, MAX_RENDER_SIDE, fit_full_page_scale
else:
    import image_evidence_worker
    from pdf_program_text import verified_monospace_lines
    from pdf_render_limits import MAX_RENDER_PIXELS, MAX_RENDER_SIDE, fit_full_page_scale

CONTRACT = "smartai.pdf.evidence"
MAX_INPUT_BYTES = 100 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024
MAX_PAGES = 10_000
MAX_PAGE_CHARACTERS = 500_000
MAX_STRUCTURE_ITEMS = 100_000
MAX_BLOCKS = 10_000
MAX_INDEX_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_RENDER_RGB_BYTES = 48 * 1024 * 1024
OPERATIONS = frozenset({"index", "detail", "render", "export_pages", "contact_sheet", "image_prepare"})
ERROR_CODES = frozenset({
    "pdf_invalid_request", "pdf_input_too_large", "pdf_invalid", "pdf_encrypted",
    "pdf_page_limit_exceeded", "pdf_page_out_of_range", "pdf_character_limit_exceeded",
    "pdf_structure_limit_exceeded", "pdf_response_too_large", "pdf_render_limit_exceeded",
    "pdf_processing_failed",
    "image_invalid", "image_input_too_large", "image_format_mismatch", "image_multiframe_unsupported",
    "image_orientation_invalid", "image_mode_unsupported", "image_pixel_limit_exceeded",
    "image_response_too_large", "image_processing_failed",
})


class EvidenceFailure(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _base(operation: str | None, *, code: str | None = None) -> dict:
    result = {"contract": "smartai.image.evidence" if operation == "image_prepare" else CONTRACT,
              "schema_version": 1, "status": "error" if code else "ok"}
    if isinstance(operation, str) and operation in OPERATIONS:
        result["operation"] = operation
    if code:
        result["code"] = code
    return result


def _integer(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise EvidenceFailure("pdf_invalid_request")
    return value


def _region(value: object) -> list[float]:
    if not isinstance(value, list) or len(value) != 4:
        raise EvidenceFailure("pdf_invalid_request")
    if any(type(item) not in {int, float} or not math.isfinite(item) or not 0 <= item <= 1 for item in value):
        raise EvidenceFailure("pdf_invalid_request")
    if value[0] >= value[2] or value[1] >= value[3]:
        raise EvidenceFailure("pdf_invalid_request")
    return [float(item) for item in value]


def _validate_request(request: object) -> dict:
    if (not isinstance(request, dict) or not isinstance(request.get("operation"), str)
            or request["operation"] not in OPERATIONS):
        raise EvidenceFailure("pdf_invalid_request")
    operation = request["operation"]
    allowed = {
        "index": {"operation", "start_page", "window_pages", "targets", "inspect_knowledge_layout", "detect_column_layout"},
        "detail": {"operation", "pages", "verify_program_text", "inspect_knowledge_layout", "detect_column_layout"},
        "render": {"operation", "page_number", "region", "scale"},
        "export_pages": {"operation", "pages"},
        "contact_sheet": {"operation", "pages", "tile_long_edge"},
        "image_prepare": {"operation", "content_type", "region"},
    }[operation]
    if set(request) - allowed:
        raise EvidenceFailure("pdf_invalid_request")
    result = dict(request)
    if "verify_program_text" in request and (type(request["verify_program_text"]) is not bool
            or not isinstance(request.get("pages"), list) or len(request["pages"]) != 1):
        raise EvidenceFailure("pdf_invalid_request")
    if (type(request.get("inspect_knowledge_layout", False)) is not bool
            or type(request.get("detect_column_layout", False)) is not bool
            or (request.get("inspect_knowledge_layout") or request.get("detect_column_layout"))
            and request.get("verify_program_text")):
        raise EvidenceFailure("pdf_invalid_request")
    if operation == "index":
        result["start_page"] = _integer(request.get("start_page", 1), 1, MAX_PAGES)
        result["window_pages"] = _integer(request.get("window_pages", 500), 1, 500)
        targets = request.get("targets", [])
        if not isinstance(targets, list) or len(targets) > 64:
            raise EvidenceFailure("pdf_invalid_request")
        if any(not isinstance(target, str) or not 1 <= len(target) <= 80 or not target.strip()
               or any(char in target for char in "\x00\r\n") for target in targets):
            raise EvidenceFailure("pdf_invalid_request")
        if len(set(targets)) != len(targets):
            raise EvidenceFailure("pdf_invalid_request")
        result["targets"] = targets
    elif operation in {"detail", "export_pages", "contact_sheet"}:
        pages = request.get("pages")
        if not isinstance(pages, list) or not 1 <= len(pages) <= (8 if operation == "contact_sheet" else 24):
            raise EvidenceFailure("pdf_invalid_request")
        for number in pages:
            _integer(number, 1, MAX_PAGES)
        if pages != sorted(set(pages)):
            raise EvidenceFailure("pdf_invalid_request")
        if operation == "contact_sheet":
            result["tile_long_edge"] = _integer(request.get("tile_long_edge", 768), 64, 1024)
    elif operation == "image_prepare":
        if not isinstance(request.get("content_type"), str) or request["content_type"] not in image_evidence_worker.FORMATS:
            raise EvidenceFailure("pdf_invalid_request")
        result["region"] = _region(request.get("region", [0, 0, 1, 1]))
    else:
        result["page_number"] = _integer(request.get("page_number"), 1, MAX_PAGES)
        result["region"] = _region(request.get("region", [0, 0, 1, 1]))
        scale = request.get("scale", 2)
        max_scale = 2 if tuple(result["region"]) == (0, 0, 1, 1) else 5
        if type(scale) not in {int, float} or not math.isfinite(scale) or not 0 < scale <= max_scale:
            raise EvidenceFailure("pdf_invalid_request")
        result["scale"] = float(scale)
    return result


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceFailure("pdf_invalid_request")
        result[key] = value
    return result


def _reject_constant(_value: str):
    raise EvidenceFailure("pdf_invalid_request")


def parse_request(raw: str) -> dict:
    try:
        if len(raw.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise EvidenceFailure("pdf_invalid_request")
        return _validate_request(json.loads(raw, object_pairs_hook=_json_object, parse_constant=_reject_constant))
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise EvidenceFailure("pdf_invalid_request") from None


def _geometry(page) -> tuple[fitz.Rect, dict]:
    rect = page.rect
    if (not all(math.isfinite(value) for value in rect) or rect.is_infinite
            or rect.width <= 0 or rect.height <= 0):
        raise EvidenceFailure("pdf_structure_limit_exceeded")
    return rect, {"page_number": page.number + 1, "width_points": rect.width,
                  "height_points": rect.height, "rotation": page.rotation}


def _normalized_box(page, box, visual: fitz.Rect) -> list[float] | None:
    if len(box) != 4 or not all(math.isfinite(value) for value in box):
        raise EvidenceFailure("pdf_structure_limit_exceeded")
    rect = fitz.Rect(box)
    if rect.is_infinite or rect.x1 < rect.x0 or rect.y1 < rect.y0:
        raise EvidenceFailure("pdf_structure_limit_exceeded")
    # Hairline vector paths still occupy visible pixels and need a nonempty region.
    if rect.width == 0:
        rect.x0 -= 0.25
        rect.x1 += 0.25
    if rect.height == 0:
        rect.y0 -= 0.25
        rect.y1 += 0.25
    rect = (rect * page.rotation_matrix) & visual
    if rect.is_empty:
        return None
    values = [(rect.x0 - visual.x0) / visual.width, (rect.y0 - visual.y0) / visual.height,
              (rect.x1 - visual.x0) / visual.width, (rect.y1 - visual.y0) / visual.height]
    return [max(0.0, min(1.0, (math.floor(value * 1_000_000) if i < 2 else math.ceil(value * 1_000_000)) / 1_000_000))
            for i, value in enumerate(values)]


def _target_pattern(target: str) -> re.Pattern:
    if re.fullmatch(r"[A-Za-z]*\d+(?:\.\d+)*", target):
        # A terminal punctuation dot is allowed, but another numbered component is not.
        return re.compile(r"(?<![A-Za-z0-9_.])" + re.escape(target) + r"(?![A-Za-z0-9_])(?!\.\d)")
    return re.compile(r"(?<!\w)" + re.escape(target) + r"(?!\w)")


_RAISED_DIGITS = str.maketrans("0123456789-−+", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁻⁺")


def _knowledge_line(spans, risks):
    """Transcribe explicit raised glyphs one for one, without interpreting the math."""
    parts = []
    for i, span in enumerate(spans):
        raw = span.get("text", "")
        if span.get("flags", 0) & 1 and raw.strip():
            previous = spans[i - 1] if i else None
            if (previous and not previous.get("flags", 0) & 1
                    and re.search(r"(?<![A-Za-z])[A-Za-z]$", parts[-1])
                    and re.fullmatch(r"[+−-]?[0-9]+", raw)
                    and span["size"] < previous["size"]
                    and 0 < previous["origin"][1] - span["origin"][1] < previous["size"]
                    and abs(span["origin"][0] - previous["bbox"][2]) < previous["size"] * .25):
                raw = raw.translate(_RAISED_DIGITS)
            else:
                risks.add("layout")
        parts.append(raw)
    return "".join(parts)


def _page_evidence(page, targets: list[str], *, detail: bool, inspect_knowledge_layout=False,
                   detect_column_layout=False) -> dict:
    visual, result = _geometry(page)
    # Do not decode/embed images in text dictionaries; image_info supplies geometry only.
    text_dict = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES, sort=False)
    raw_blocks = text_dict.get("blocks", [])
    if len(raw_blocks) > MAX_BLOCKS:
        raise EvidenceFailure("pdf_structure_limit_exceeded")
    blocks = []
    text_parts = []
    char_count = 0
    item_count = 0
    risks: set[str] = set()
    short_lines = line_count = 0
    split_rows = 0
    text_boxes = []
    for block in raw_blocks:
        if block.get("type") != 0:
            continue
        lines = []
        previous_box = None
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            item_count += 1 + len(spans)
            if item_count > MAX_STRUCTURE_ITEMS:
                raise EvidenceFailure("pdf_structure_limit_exceeded")
            content = (_knowledge_line(spans, risks) if inspect_knowledge_layout
                       else "".join(span.get("text", "") for span in spans))
            if content:
                lines.append(content)
                line_count += 1
                short_lines += len(content.strip()) < 4
                if detect_column_layout or (detail and inspect_knowledge_layout):
                    # PDF writers can place both columns in a single block.
                    # Repeated, widely separated lines on the same baseline can
                    # also be table cells. Do not guess or reorder native text.
                    box = line["bbox"]
                    if (previous_box and min(previous_box[3], box[3]) > max(previous_box[1], box[1])
                            and max(box[0] - previous_box[2], previous_box[0] - box[2]) > visual.width * .12):
                        split_rows += 1
                    previous_box = box
            if tuple(line.get("dir", (1, 0))) != (1, 0):
                risks.add("layout")
            if any(span.get("flags", 0) & 1 or any(name in span.get("font", "").lower()
                   for name in ("math", "symbol", "cmsy", "cmmi")) for span in spans):
                risks.add("math")
        if not lines:
            continue
        text = "\n".join(lines) + "\n"
        start = char_count
        char_count += len(text)
        if char_count > MAX_PAGE_CHARACTERS:
            raise EvidenceFailure("pdf_character_limit_exceeded")
        region = _normalized_box(page, block["bbox"], visual)
        if region is None:
            raise EvidenceFailure("pdf_structure_limit_exceeded")
        text_parts.append(text)
        text_boxes.append(region)
        blocks.append({"order_index": len(blocks), "kind": "text", "region": region,
                       "text": text, "native_char_start": start, "native_char_end": char_count})
    native_text = "".join(text_parts)
    if any(unicodedata.category(char) == "Sm" or char in "_^" for char in native_text):
        risks.add("math")
    damaged = any(char == "\ufffd" or (unicodedata.category(char) == "Cc" and char not in "\n\t\r") for char in native_text)
    if damaged or (line_count >= 8 and short_lines * 2 > line_count):
        risks.add("damaged_text")
    # These are candidate layout risks, not a recovered reading-order assertion.
    for left, right in zip(text_boxes, text_boxes[1:]):
        if min(left[3], right[3]) > max(left[1], right[1]) and (left[2] < right[0] or right[2] < left[0]):
            risks.add("layout")

    if detect_column_layout and split_rows >= 2:
        risks.add("layout")

    images = page.get_image_info(hashes=False, xrefs=False)
    drawings = page.get_cdrawings()
    annotation_refs = page.annot_xrefs()
    if len(images) + len(drawings) + len(annotation_refs) + len(blocks) > MAX_BLOCKS:
        raise EvidenceFailure("pdf_structure_limit_exceeded")
    horizontal = vertical = 0
    for image in images:
        region = _normalized_box(page, image["bbox"], visual)
        if region is not None:
            risks.add("diagram")
            blocks.append({"order_index": len(blocks), "kind": "image", "region": region,
                           "text": "", "native_char_start": None, "native_char_end": None})
    # Dense pen strokes can exceed the segment-analysis budget on an ordinary
    # page. Retain each path's bounds for visual reading without traversing
    # its segments to infer table lines. The block and text limits still apply.
    inspect_segments = item_count + sum(len(path.get("items", ())) for path in drawings) <= MAX_STRUCTURE_ITEMS
    for drawing in drawings:
        region = _normalized_box(page, drawing["rect"], visual)
        if region is None:
            continue
        risks.add("diagram")
        blocks.append({"order_index": len(blocks), "kind": "drawing", "region": region,
                       "text": "", "native_char_start": None, "native_char_end": None})
        if not inspect_segments:
            risks.add("layout")
            continue
        for item in drawing.get("items", ()):
            if item[0] == "re":
                horizontal += 2
                vertical += 2
            elif item[0] == "l":
                horizontal += abs(item[1][1] - item[2][1]) < 0.1
                vertical += abs(item[1][0] - item[2][0]) < 0.1
    if horizontal >= 2 and vertical >= 2:
        risks.add("table")
    if annotation_refs:
        risks.add("layout")
        if any(item[1] == fitz.PDF_ANNOT_INK for item in annotation_refs):
            risks.add("handwriting")
    # Only an empty content-stream set without annotations is certified here.
    # An unrecognized/scanned/painted-white page is never inferred to be blank.
    verified_blank = not (native_text or images or drawings or annotation_refs or page.get_contents() or page.first_widget)
    quality = "missing" if not char_count else ("suspect" if damaged or "damaged_text" in risks or not native_text.strip() else "clean")
    result["observation"] = {"page_number": page.number + 1, "native_char_count": char_count,
                             "native_quality": quality, "verified_blank": verified_blank, "risks": sorted(risks)}
    if not native_text.strip() and 2 <= len(images) <= 12 and not drawings:
        panels = []
        for block in blocks:
            if block["kind"] != "image":
                continue
            x0, y0, x1, y1 = block["region"]
            width, height = (x1-x0)*visual.width, (y1-y0)*visual.height
            if x1-x0 >= .25 and 12 <= height <= 95 and width >= 4 * height:
                panels.append(block["region"])
        if panels:
            result["observation"]["formula_panels"] = [dict(zip(("x0","y0","x1","y1"), box))
                for box in sorted(panels, key=lambda box:(box[1],box[0]))[:2]]
    result["target_matches"] = [target for target in targets if _target_pattern(target).search(native_text)]
    if detail:
        result.update(page_index=page.number, native_text=native_text, blocks=blocks)
        if split_rows >= 2:
            # This ambiguity alone is not a missing layer. Keep the native
            # order and flag it for review without overriding visual risks.
            result["reading_order_unverified"] = True
        # Some tablet exports use one PDF point per source pixel. Verify every
        # painted layer before treating the original pixel grid as sufficient.
        if (images and not (page.rotation or raw_blocks or drawings or annotation_refs)
                and fit_full_page_scale(visual.width, visual.height, 2) < 2
                and all(image["width"] == visual.width and image["height"] == visual.height
                        and tuple(image["transform"]) == (visual.width, 0, 0, visual.height, 0, 0)
                        for image in images)
                and all(kind == "fill-image" for kind, _ in page.get_bboxlog())
                and all(not mask or (page.parent.xref_get_key(mask, "Width") == ("int", str(width))
                                     and page.parent.xref_get_key(mask, "Height") == ("int", str(height)))
                        for _, mask, width, height, *_ in page.get_images())):
            result["native_size_raster"] = True
    return result


def _render(page, request: dict, total_pages: int) -> dict:
    visual, _ = _geometry(page)
    region = request["region"]
    clip = fitz.Rect(visual.x0 + region[0] * visual.width, visual.y0 + region[1] * visual.height,
                     visual.x0 + region[2] * visual.width, visual.y0 + region[3] * visual.height)
    matrix = fitz.Matrix(request["scale"], request["scale"])
    bounds = clip * matrix
    width = math.ceil(bounds.x1) - math.floor(bounds.x0)
    height = math.ceil(bounds.y1) - math.floor(bounds.y0)
    if (min(width, height) < 1 or max(width, height) > MAX_RENDER_SIDE or width * height > MAX_RENDER_PIXELS
            or width * height * 3 > MAX_RENDER_RGB_BYTES):
        raise EvidenceFailure("pdf_render_limit_exceeded")
    # get_pixmap respects page rotation; clip is already in visible-page coordinates.
    pixmap = page.get_pixmap(matrix=matrix, colorspace=fitz.csRGB, alpha=False, clip=clip, annots=True)
    if (min(pixmap.width, pixmap.height) < 1 or max(pixmap.width, pixmap.height) > MAX_RENDER_SIDE
            or pixmap.width * pixmap.height > MAX_RENDER_PIXELS
            or pixmap.width * pixmap.height * pixmap.n > MAX_RENDER_RGB_BYTES):
        raise EvidenceFailure("pdf_render_limit_exceeded")
    png = pixmap.tobytes("png")
    if len(png) * 4 // 3 > MAX_RESPONSE_BYTES:
        raise EvidenceFailure("pdf_response_too_large")
    return {"total_pages": total_pages, "page_number": page.number + 1, "region": region,
            "width": pixmap.width, "height": pixmap.height, "content_type": "image/png",
            "payload_b64": base64.b64encode(png).decode("ascii")}


def _contact_sheet(document, request: dict) -> dict:
    from PIL import Image, ImageDraw, ImageFont

    numbers, edge = request["pages"], request["tile_long_edge"]
    columns = min(2, len(numbers))
    rows = math.ceil(len(numbers) / columns)
    gap, label_height = 8, 24
    width = columns * edge + (columns + 1) * gap
    height = rows * (edge + label_height) + (rows + 1) * gap
    if max(width, height) > MAX_RENDER_SIDE or width * height > MAX_RENDER_PIXELS:
        raise EvidenceFailure("pdf_render_limit_exceeded")
    sheet = Image.new("RGB", (width, height), "white")
    try:
        draw = ImageDraw.Draw(sheet)
        try:
            font = ImageFont.load_default(size=16)
        except TypeError:
            font = ImageFont.load_default()
        tiles = []
        for index, number in enumerate(numbers):
            page = document[number - 1]
            visual, geometry = _geometry(page)
            scale = (edge - 0.001) / max(visual.width, visual.height)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB,
                                     alpha=False, annots=True)
            if min(pixmap.width, pixmap.height) < 1 or max(pixmap.width, pixmap.height) > edge:
                raise EvidenceFailure("pdf_render_limit_exceeded")
            column, row = index % columns, index // columns
            left, top = gap + column * (edge + gap), gap + row * (edge + label_height + gap)
            image_left = left + (edge - pixmap.width) // 2
            image_top = top + label_height + (edge - pixmap.height) // 2
            page_box = [image_left, image_top, image_left + pixmap.width, image_top + pixmap.height]
            with Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples) as rendered:
                sheet.paste(rendered, (image_left, image_top))
            draw.text((left + 2, top + 3), f"Page {number}", fill="black", font=font)
            tiles.append({
                **geometry, "tile_id": index + 1,
                "tile_bbox_pixels": [left, top, left + edge, top + label_height + edge],
                "page_bbox_pixels": page_box,
                "page_region": [page_box[0] / width, page_box[1] / height,
                                page_box[2] / width, page_box[3] / height],
                "render_width": pixmap.width, "render_height": pixmap.height,
            })
        payload = image_evidence_worker.png_payload(sheet, limit=MAX_RESPONSE_BYTES, code="pdf_response_too_large")
        return {"total_pages": document.page_count, "page_numbers": numbers, "tile_long_edge": edge,
                "tiles": tiles, "width": width, "height": height, "content_type": "image/png",
                "payload_b64": payload}
    finally:
        sheet.close()


def _process(request: dict, body: bytes) -> dict:
    if request["operation"] == "image_prepare":
        return image_evidence_worker.prepare_image(body, request)
    if len(body) > MAX_INPUT_BYTES:
        raise EvidenceFailure("pdf_input_too_large")
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    try:
        document = fitz.open(stream=body, filetype="pdf")
    except Exception:
        raise EvidenceFailure("pdf_invalid") from None
    with document:
        if document.needs_pass:
            raise EvidenceFailure("pdf_encrypted")
        if not 1 <= document.page_count <= MAX_PAGES:
            raise EvidenceFailure("pdf_page_limit_exceeded")
        total = document.page_count
        operation = request["operation"]
        if operation == "index":
            start = request["start_page"]
            if start > total:
                raise EvidenceFailure("pdf_page_out_of_range")
            end = min(total, start + request["window_pages"] - 1)
            return {"total_pages": total, "window_start": start, "window_end": end,
                    "complete_window": True,
                    "pages": [_page_evidence(document[number - 1], request["targets"], detail=False,
                                             inspect_knowledge_layout=request.get("inspect_knowledge_layout", False),
                                             detect_column_layout=request.get("detect_column_layout", False))
                              for number in range(start, end + 1)]}
        numbers = request.get("pages", [request.get("page_number")])
        if any(number > total for number in numbers):
            raise EvidenceFailure("pdf_page_out_of_range")
        if operation == "detail":
            pages = [_page_evidence(document[n - 1], [], detail=True,
                                    detect_column_layout=request.get("detect_column_layout", False),
                                    inspect_knowledge_layout=request.get("inspect_knowledge_layout", False))
                     for n in numbers]
            if request.get("verify_program_text"):
                page = pages[0]
                page["verified_program_lines"] = verified_monospace_lines(document[numbers[0] - 1], page["native_text"])
            return {"total_pages": total, "pages": pages}
        if operation == "render":
            return _render(document[numbers[0] - 1], request, total)
        if operation == "contact_sheet":
            return _contact_sheet(document, request)
        with fitz.open() as selected:
            for number in numbers:
                selected.insert_pdf(document, from_page=number - 1, to_page=number - 1)
            # A fresh trailer ID would change otherwise identical model inputs
            # on every export and defeat exact, byte-bound evidence reuse.
            output = selected.tobytes(garbage=3, deflate=True, no_new_id=True)
        if len(output) * 4 // 3 > MAX_RESPONSE_BYTES:
            raise EvidenceFailure("pdf_response_too_large")
        return {"total_pages": total, "page_numbers": numbers, "content_type": "application/pdf",
                "payload_b64": base64.b64encode(output).decode("ascii")}


def response_bytes(request: object, body: bytes) -> bytes:
    operation = request.get("operation") if isinstance(request, dict) else None
    if not isinstance(operation, str) or operation not in OPERATIONS:
        operation = None
    try:
        validated = _validate_request(request)
        payload = _base(operation) | _process(validated, body)
        serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        limit = MAX_INDEX_BYTES if operation == "index" else MAX_RESPONSE_BYTES
        if len(serialized) > limit:
            raise EvidenceFailure("image_response_too_large" if operation == "image_prepare" else "pdf_response_too_large")
        return serialized
    except EvidenceFailure as exc:
        payload = _base(operation, code=exc.code)
    except image_evidence_worker.ImageFailure as exc:
        payload = _base(operation, code=exc.code)
    except (MemoryError, OverflowError, RecursionError) as exc:
        code = "image_processing_failed" if operation == "image_prepare" else "pdf_structure_limit_exceeded"
        if isinstance(exc, MemoryError) and sys.argv[-1] == "--class-zip":
            code = "pdf_processing_unavailable"
        payload = _base(operation, code=code)
    except Exception:
        payload = _base(operation, code="image_processing_failed" if operation == "image_prepare" else "pdf_processing_failed")
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def run_cli(raw_request: str) -> int:
    try:
        request = parse_request(raw_request)
        limit = image_evidence_worker.MAX_INPUT_BYTES if request["operation"] == "image_prepare" else MAX_INPUT_BYTES
        response = response_bytes(request, sys.stdin.buffer.read(limit + 1))
    except EvidenceFailure as exc:
        response = json.dumps(_base(None, code=exc.code), separators=(",", ":")).encode("utf-8")
    except Exception:
        response = json.dumps(_base(None, code="pdf_invalid_request"), separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(response)
    return 0
