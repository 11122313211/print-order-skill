#!/usr/bin/env python3
"""纯标准库本地深度 PDF 对象流解析器（零第三方依赖）。

复刻上游 PrintOps `frontend/src/engines/core/pdfParserCore.mjs` 的核心解析契约：
- 使用 Python 标准库 `zlib` 在有界防炸弹预算内本地解压 `FlateDecode` 流
  （优先 `/Type /ObjStm`、`/Type /XRef`，其次普通轻量流）；
- 沿 `/Catalog -> /Pages -> /Kids` 继承 `MediaBox / CropBox / Rotate`，
  逐页分析尺寸与方向一致性；
- 结合旋转角实测 `BleedBox / MediaBox vs TrimBox` 四边出血（mm）；
- 提取位图尺寸并过滤小图标/二维码/装饰条误报，输出疑似低分辨率线索；
- 识别 `DeviceRGB / DeviceCMYK / Separation / DeviceN / ICCBased` 颜色空间、
  加密、透明度、叠印与字体嵌入标记。

所有结果仅作本地印前线索，不替代专业印前检查，且绝不抛出未捕获异常。
"""
from __future__ import annotations

import json
import math
import re
import zlib
from pathlib import Path
from typing import Any

PT_TO_MM = 25.4 / 72.0
SIZE_TOLERANCE_MM = 1.5

MAX_DECOMPRESSED_STREAMS = 64
MAX_OBJSTM_INPUT_BYTES = 1024 * 1024
MAX_GENERIC_STREAM_INPUT_BYTES = 256 * 1024
MAX_STREAM_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_TOTAL_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_VARIANTS = 6
MAX_SAMPLE_PAGES = 5
MAX_MISMATCH_PAGES = 8
MAX_LOW_RES_SAMPLES = 4
MAX_JSON_BYTES = 7600

UNSUPPORTED_FILTERS = (
    "DCTDecode",
    "JPXDecode",
    "JBIG2Decode",
    "CCITTFaxDecode",
    "LZWDecode",
    "ASCIIHexDecode",
    "ASCII85Decode",
    "RunLengthDecode",
    "Crypt",
)
_UNSUPPORTED_FILTER_RE = re.compile(
    r"/(?:" + "|".join(UNSUPPORTED_FILTERS) + r")(?![A-Za-z0-9_])"
)
_OBJ_RE = re.compile(r"(\d+)\s+(\d+)\s+obj\b([\s\S]*?)\bendobj\b")
_BOX_PATTERNS = {
    name: re.compile(
        rf"/{name}\s*\[\s*(-?\d+(?:\.\d+)?|-?\.\d+)\s+(-?\d+(?:\.\d+)?|-?\.\d+)\s+"
        rf"(-?\d+(?:\.\d+)?|-?\.\d+)\s+(-?\d+(?:\.\d+)?|-?\.\d+)\s*\]"
    )
    for name in ("MediaBox", "CropBox", "TrimBox", "BleedBox")
}


def _create_fallback_inspection(file_size_bytes: int = 0) -> dict[str, Any]:
    return {
        "readable": False,
        "isPdf": False,
        "pdfVersion": None,
        "pageCount": None,
        "encrypted": False,
        "hasEof": False,
        "boxes": {"media": None, "crop": None, "trim": None, "bleed": None},
        "firstPageRotate": 0,
        "colorSpaces": [],
        "fontEmbedding": "unknown",
        "imageCount": 0,
        "hasTransparency": False,
        "hasOverprint": False,
        "compressedStreams": {"detected": 0, "decoded": 0, "objStmCount": 0},
        "pageSummary": {
            "analyzedPages": 0,
            "uniformSize": True,
            "mixedOrientation": False,
            "variants": [],
            "mismatchPages": [],
        },
        "bleedAnalysis": {"source": "none", "minMm": None, "maxMm": None},
        "imageSummary": {
            "count": 0,
            "minWidthPx": None,
            "minHeightPx": None,
            "lowResCount": 0,
            "lowResSuspects": [],
        },
        "fileSizeBytes": file_size_bytes,
    }


def _round1(value: float) -> float:
    return round(value, 1)


def _round2(value: float) -> float:
    val = round(value, 2)
    return 0.0 if val == 0.0 else val


def _is_pdf_delimiter(ch: str) -> bool:
    code = ord(ch)
    return code <= 32 or ch in "()<>[]{}/%"


def _find_preceding_dict(raw_text: str, stream_index: int) -> str | None:
    cursor = stream_index - 1
    while cursor >= 0 and ord(raw_text[cursor]) <= 32:
        cursor -= 1
    if cursor < 1 or raw_text[cursor] != ">" or raw_text[cursor - 1] != ">":
        return None
    dict_end = cursor + 1
    min_start = max(0, dict_end - 16384)
    depth = 0
    i = cursor
    while i >= min_start:
        ch = raw_text[i]
        if ch == ">" and i > min_start and raw_text[i - 1] == ">":
            depth += 1
            i -= 2
            continue
        if ch == "<" and i > min_start and raw_text[i - 1] == "<":
            depth -= 1
            if depth == 0:
                return raw_text[i - 1 : dict_end]
            i -= 2
            continue
        i -= 1
    return None


def _scan_streams(raw_text: str) -> tuple[list[dict[str, Any]], list[tuple[int, int]]]:
    streams: list[dict[str, Any]] = []
    binary_ranges: list[tuple[int, int]] = []
    total_len = len(raw_text)
    search_pos = 0

    while search_pos < total_len:
        idx = raw_text.find("stream", search_pos)
        if idx == -1:
            break
        prev_ok = idx == 0 or _is_pdf_delimiter(raw_text[idx - 1])
        after_kw = idx + 6
        if not prev_ok or after_kw >= total_len:
            search_pos = after_kw
            continue

        c1 = raw_text[after_kw]
        c2 = raw_text[after_kw + 1] if after_kw + 1 < total_len else ""
        if c1 == "\r" and c2 == "\n":
            data_start = after_kw + 2
        elif c1 in ("\n", "\r"):
            data_start = after_kw + 1
        else:
            search_pos = after_kw
            continue

        dict_text = _find_preceding_dict(raw_text, idx)
        if not dict_text:
            search_pos = after_kw
            continue

        data_end = -1
        next_pos = data_start
        direct_len = re.search(r"/Length\s+(\d+)(?!\s+\d+\s+R)\b", dict_text)
        if direct_len:
            declared = int(direct_len.group(1))
            if 0 <= declared and data_start + declared <= total_len:
                probe_start = data_start + declared
                probe_slice = raw_text[probe_start : min(total_len, probe_start + 32)]
                end_match = re.match(r"^\s*endstream\b", probe_slice)
                if end_match:
                    data_end = probe_start
                    next_pos = probe_start + len(end_match.group(0))

        if data_end == -1:
            end_idx = raw_text.find("endstream", data_start)
            if end_idx == -1:
                break
            data_end = end_idx
            if data_end > data_start and raw_text[data_end - 1] == "\n":
                data_end -= 1
            if data_end > data_start and raw_text[data_end - 1] == "\r":
                data_end -= 1
            next_pos = end_idx + 9

        binary_ranges.append((data_start, data_end))

        has_flate = bool(re.search(r"/FlateDecode(?![A-Za-z0-9_])", dict_text))
        has_other_filter = bool(_UNSUPPORTED_FILTER_RE.search(dict_text))
        is_objstm = bool(re.search(r"/Type\s*/ObjStm(?![A-Za-z0-9_])", dict_text))
        is_xref = bool(re.search(r"/Type\s*/XRef(?![A-Za-z0-9_])", dict_text))
        is_image = bool(re.search(r"/Subtype\s*/Image(?![A-Za-z0-9_])", dict_text))
        is_font_stream = bool(
            re.search(r"/Length1\b", dict_text)
            or re.search(r"/Subtype\s*/(?:Type1C|CIDFontType0C|OpenType)(?![A-Za-z0-9_])", dict_text)
        )

        if has_flate and not has_other_filter and not is_image and not is_font_stream and data_end > data_start:
            first_m = re.search(r"/First\s+(\d+)", dict_text)
            n_m = re.search(r"/N\s+(\d+)", dict_text)
            has_predictor = bool(re.search(r"/Predictor\s+([2-9]|\d{2,})", dict_text))
            streams.append(
                {
                    "dataStart": data_start,
                    "dataEnd": data_end,
                    "length": data_end - data_start,
                    "isObjStm": is_objstm,
                    "isXRef": is_xref,
                    "hasPredictor": has_predictor,
                    "first": int(first_m.group(1)) if first_m else None,
                    "count": int(n_m.group(1)) if n_m else None,
                    "priority": 0 if is_objstm else (1 if is_xref else 2),
                }
            )

        search_pos = next_pos

    return streams, binary_ranges


def _strip_binary_ranges(raw_text: str, binary_ranges: list[tuple[int, int]]) -> str:
    if not binary_ranges:
        return raw_text
    parts: list[str] = []
    cursor = 0
    for start, end in binary_ranges:
        if start > cursor:
            parts.append(raw_text[cursor:start])
        parts.append("\n")
        cursor = max(cursor, end)
    if cursor < len(raw_text):
        parts.append(raw_text[cursor:])
    return "".join(parts)


def _try_decompress(raw: bytes, wbits: int, max_output: int) -> bytes | None:
    try:
        dec = zlib.decompressobj(wbits)
        out = dec.decompress(raw, max_output)
        if len(out) < max_output:
            out += dec.flush(max_output - len(out))
        return out if out else None
    except zlib.error:
        return None


def _inflate_flate_stream(raw: bytes, max_output: int) -> bytes | None:
    inflated = _try_decompress(raw, 15, max_output)
    if inflated:
        return inflated
    raw_inflated = _try_decompress(raw, -15, max_output)
    if raw_inflated:
        return raw_inflated
    if len(raw) > 2 and (raw[0] & 0x0F) == 8:
        return _try_decompress(raw[2:], -15, max_output)
    return None


def _parse_objstm_entries(decoded_text: str, first: int | None, count: int | None) -> list[dict[str, Any]] | None:
    if first is None or first <= 0 or first >= len(decoded_text):
        return None
    header_slice = decoded_text[:first]
    tokens = re.findall(r"\d+", header_slice)
    if len(tokens) < 2:
        return None
    pair_count = min(count, len(tokens) // 2) if (count is not None and count > 0) else (len(tokens) // 2)
    if pair_count <= 0:
        return None

    index_pairs: list[tuple[int, int]] = []
    for i in range(pair_count):
        obj_num = int(tokens[i * 2])
        rel_offset = int(tokens[i * 2 + 1])
        if rel_offset >= 0:
            index_pairs.append((obj_num, first + rel_offset))
    if not index_pairs:
        return None

    entries: list[dict[str, Any]] = []
    text_len = len(decoded_text)
    for i, (obj_num, start) in enumerate(index_pairs):
        end = index_pairs[i + 1][1] if i + 1 < len(index_pairs) else text_len
        if 0 <= start < text_len and end > start:
            entries.append({"objNum": obj_num, "text": decoded_text[start : min(end, text_len)]})
    return entries or None


def _extract_top_dictionaries(text: str) -> list[str]:
    dicts: list[str] = []
    length = len(text)
    i = 0
    depth = 0
    start = -1

    while i < length:
        ch = text[i]
        if ch == "%":
            while i < length and text[i] not in ("\n", "\r"):
                i += 1
            continue
        if ch == "(":
            paren_depth = 1
            i += 1
            while i < length and paren_depth > 0:
                c = text[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "(":
                    paren_depth += 1
                elif c == ")":
                    paren_depth -= 1
                i += 1
            continue
        if ch == "<":
            if i + 1 < length and text[i + 1] == "<":
                if depth == 0:
                    start = i
                depth += 1
                i += 2
                continue
            i += 1
            while i < length and text[i] != ">":
                i += 1
            i += 1
            continue
        if ch == ">" and i + 1 < length and text[i + 1] == ">":
            if depth > 0:
                depth -= 1
                if depth == 0 and start != -1:
                    dicts.append(text[start : i + 2])
                    start = -1
            i += 2
            continue
        i += 1
    return dicts


def _parse_box_from_text(text: str, box_name: str) -> list[float] | None:
    match = _BOX_PATTERNS[box_name].search(text)
    if not match:
        return None
    nums = [float(match.group(k)) for k in range(1, 5)]
    if any(not math.isfinite(n) for n in nums):
        return None
    return nums


def _normalize_rect(box: list[float] | None) -> tuple[float, float, float, float] | None:
    if not isinstance(box, list) or len(box) != 4:
        return None
    if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in box):
        return None
    return (min(box[0], box[2]), min(box[1], box[3]), max(box[0], box[2]), max(box[1], box[3]))


def _parse_rotate(text: str) -> int | None:
    match = re.search(r"/Rotate\s+(-?\d+)\b", text)
    if not match:
        return None
    norm = int(match.group(1)) % 360
    return norm if norm in (0, 90, 180, 270) else 0


def _parse_kids_refs(text: str) -> list[int]:
    match = re.search(r"/Kids\s*\[([\s\S]*?)\]", text)
    if not match:
        return []
    return [int(m.group(1)) for m in re.finditer(r"(\d+)\s+\d+\s+R", match.group(1))]


def _parse_parent_ref(text: str) -> int | None:
    match = re.search(r"/Parent\s+(\d+)\s+\d+\s+R", text)
    return int(match.group(1)) if match else None


def _parse_page_dict(dict_text: str, obj_num: int | None) -> dict[str, Any]:
    return {
        "objNum": obj_num,
        "parent": _parse_parent_ref(dict_text),
        "media": _parse_box_from_text(dict_text, "MediaBox"),
        "crop": _parse_box_from_text(dict_text, "CropBox"),
        "trim": _parse_box_from_text(dict_text, "TrimBox"),
        "bleed": _parse_box_from_text(dict_text, "BleedBox"),
        "rotate": _parse_rotate(dict_text),
    }


def _compute_page_metrics(page: dict[str, Any]) -> dict[str, Any] | None:
    effective = page.get("trim") or page.get("crop") or page.get("media")
    rect = _normalize_rect(effective)
    if rect is None:
        return None
    raw_w = (rect[2] - rect[0]) * PT_TO_MM
    raw_h = (rect[3] - rect[1]) * PT_TO_MM
    if raw_w <= 0 or raw_h <= 0:
        return None
    rot = page.get("rotate") or 0
    swapped = rot in (90, 270)
    width_mm = _round1(raw_h if swapped else raw_w)
    height_mm = _round1(raw_w if swapped else raw_h)
    if abs(width_mm - height_mm) <= SIZE_TOLERANCE_MM:
        orientation = "square"
    elif width_mm > height_mm:
        orientation = "landscape"
    else:
        orientation = "portrait"
    return {"widthMm": width_mm, "heightMm": height_mm, "orientation": orientation}


def _rotate_bleed_sides(left: float, right: float, bottom: float, top: float, rotate: int) -> dict[str, float]:
    norm = int(rotate or 0) % 360
    if norm == 90:
        return {"left": bottom, "right": top, "bottom": right, "top": left}
    if norm == 180:
        return {"left": right, "right": left, "bottom": top, "top": bottom}
    if norm == 270:
        return {"left": top, "right": bottom, "bottom": left, "top": right}
    return {"left": left, "right": right, "bottom": bottom, "top": top}


def _measure_page_bleed(item: dict[str, Any]) -> dict[str, Any] | None:
    rot = int(item.get("rotate") or 0)
    trim_rect = _normalize_rect(item.get("trim"))
    bleed_rect = _normalize_rect(item.get("bleed"))
    if trim_rect and bleed_rect:
        sides = _rotate_bleed_sides(
            _round2((trim_rect[0] - bleed_rect[0]) * PT_TO_MM),
            _round2((bleed_rect[2] - trim_rect[2]) * PT_TO_MM),
            _round2((trim_rect[1] - bleed_rect[1]) * PT_TO_MM),
            _round2((bleed_rect[3] - trim_rect[3]) * PT_TO_MM),
            rot,
        )
        vals = (sides["left"], sides["right"], sides["bottom"], sides["top"])
        return {
            "source": "bleed_vs_trim",
            "minMm": _round2(min(vals)),
            "maxMm": _round2(max(vals)),
            "sidesMm": sides,
        }

    media_rect = _normalize_rect(item.get("media"))
    if trim_rect and media_rect:
        sides = _rotate_bleed_sides(
            _round2((trim_rect[0] - media_rect[0]) * PT_TO_MM),
            _round2((media_rect[2] - trim_rect[2]) * PT_TO_MM),
            _round2((trim_rect[1] - media_rect[1]) * PT_TO_MM),
            _round2((media_rect[3] - trim_rect[3]) * PT_TO_MM),
            rot,
        )
        vals = (sides["left"], sides["right"], sides["bottom"], sides["top"])
        min_side, max_side = min(vals), max(vals)
        if min_side >= -0.05 and 1.0 <= max_side <= 15.0:
            return {
                "source": "media_vs_trim",
                "minMm": max(0.0, _round2(min_side)),
                "maxMm": _round2(max_side),
                "sidesMm": sides,
            }
    return None


def _compute_bleed_analysis(pages: list[dict[str, Any]], fallback_boxes: dict[str, Any]) -> dict[str, Any]:
    candidates = (
        [
            {
                "pageNumber": idx + 1,
                "media": p["media"],
                "trim": p["trim"],
                "bleed": p["bleed"],
                "rotate": p.get("rotate") or 0,
            }
            for idx, p in enumerate(pages)
        ]
        if pages
        else [{"pageNumber": 1, **fallback_boxes, "rotate": 0}]
    )

    worst: dict[str, Any] | None = None
    global_max: float | None = None
    pages_checked = 0

    for item in candidates:
        measured = _measure_page_bleed(item)
        if not measured:
            continue
        pages_checked += 1
        if global_max is None or measured["maxMm"] > global_max:
            global_max = measured["maxMm"]
        if (
            worst is None
            or measured["minMm"] < worst["minMm"]
            or (
                measured["minMm"] == worst["minMm"]
                and worst["source"] != "bleed_vs_trim"
                and measured["source"] == "bleed_vs_trim"
            )
        ):
            worst = {**measured, "worstPage": item["pageNumber"]}

    if worst is None:
        return {"source": "none", "minMm": None, "maxMm": None}

    out: dict[str, Any] = {
        "source": worst["source"],
        "minMm": worst["minMm"],
        "maxMm": global_max if global_max is not None else worst["maxMm"],
        "sidesMm": worst["sidesMm"],
        "pagesChecked": pages_checked,
    }
    if len(pages) > 1:
        out["worstPage"] = worst["worstPage"]
    return out


def _summarize_pages(ordered_pages: list[dict[str, Any]]) -> dict[str, Any]:
    analyzed: list[dict[str, Any]] = []
    for idx, page in enumerate(ordered_pages):
        metrics = _compute_page_metrics(page)
        if metrics:
            analyzed.append({"pageNumber": idx + 1, **metrics})

    if not analyzed:
        return {
            "analyzedPages": 0,
            "uniformSize": True,
            "mixedOrientation": False,
            "variants": [],
            "mismatchPages": [],
        }

    first = analyzed[0]
    uniform_size = True
    has_landscape = False
    has_portrait = False
    mismatch_pages: list[int] = []
    variants: list[dict[str, Any]] = []

    for item in analyzed:
        if item["orientation"] == "landscape":
            has_landscape = True
        elif item["orientation"] == "portrait":
            has_portrait = True

        exact = (
            abs(item["widthMm"] - first["widthMm"]) <= SIZE_TOLERANCE_MM
            and abs(item["heightMm"] - first["heightMm"]) <= SIZE_TOLERANCE_MM
        )
        rotated = (
            abs(item["widthMm"] - first["heightMm"]) <= SIZE_TOLERANCE_MM
            and abs(item["heightMm"] - first["widthMm"]) <= SIZE_TOLERANCE_MM
        )
        if not exact and not rotated:
            uniform_size = False
        if not exact and len(mismatch_pages) < MAX_MISMATCH_PAGES:
            mismatch_pages.append(item["pageNumber"])

        bucket = next(
            (
                v
                for v in variants
                if abs(v["widthMm"] - item["widthMm"]) <= SIZE_TOLERANCE_MM
                and abs(v["heightMm"] - item["heightMm"]) <= SIZE_TOLERANCE_MM
            ),
            None,
        )
        if bucket is None:
            bucket = {
                "widthMm": item["widthMm"],
                "heightMm": item["heightMm"],
                "orientation": item["orientation"],
                "count": 0,
                "samplePages": [],
            }
            variants.append(bucket)
        bucket["count"] += 1
        if len(bucket["samplePages"]) < MAX_SAMPLE_PAGES:
            bucket["samplePages"].append(item["pageNumber"])

    variants.sort(key=lambda v: v["count"], reverse=True)
    return {
        "analyzedPages": len(analyzed),
        "uniformSize": uniform_size,
        "mixedOrientation": has_landscape and has_portrait,
        "variants": variants[:MAX_VARIANTS],
        "mismatchPages": mismatch_pages,
    }


def _summarize_images(image_dicts: list[str], ref_page_metrics: dict[str, Any] | None) -> dict[str, Any]:
    count = 0
    min_width_px: int | None = None
    min_height_px: int | None = None
    low_res_count = 0
    suspects: list[dict[str, Any]] = []

    page_in_w = ref_page_metrics["widthMm"] / 25.4 if ref_page_metrics else None
    page_in_h = ref_page_metrics["heightMm"] / 25.4 if ref_page_metrics else None
    max_page_in = max(page_in_w, page_in_h) if (page_in_w and page_in_h) else None
    min_page_in = min(page_in_w, page_in_h) if (page_in_w and page_in_h) else None

    for d in image_dicts:
        count += 1
        w_m = re.search(r"/Width\s+(\d+)\b", d)
        h_m = re.search(r"/Height\s+(\d+)\b", d)
        if not (w_m and h_m):
            continue
        w_px, h_px = int(w_m.group(1)), int(h_m.group(1))
        if w_px <= 0 or h_px <= 0:
            continue

        if min_width_px is None or w_px < min_width_px:
            min_width_px = w_px
        if min_height_px is None or h_px < min_height_px:
            min_height_px = h_px

        if re.search(r"/ImageMask\s+true\b", d) or w_px <= 32 or h_px <= 32:
            continue

        estimated_dpi: int | None = None
        is_low_res = False
        dpi_basis: str | None = None
        if max_page_in and min_page_in:
            max_px, min_px = max(w_px, h_px), min(w_px, h_px)
            img_aspect = max_px / min_px
            page_aspect = max_page_in / min_page_in
            aspect_diff = max(img_aspect / page_aspect, page_aspect / img_aspect)
            is_square_graphic = (
                abs(w_px - h_px) <= max(2, round(max_px * 0.02))
                and page_aspect >= 1.2
                and min_px >= 240
            )
            is_strip_graphic = aspect_diff > 1.6
            if not is_square_graphic and not is_strip_graphic:
                estimated_dpi = round(min(max_px / max_page_in, min_px / min_page_in))
                dpi_basis = "full_page_lower_bound"
                if estimated_dpi < 180 or ((w_px < 300 or h_px < 300) and estimated_dpi < 250):
                    is_low_res = True
        elif w_px < 300 and h_px < 300:
            is_low_res = True

        if is_low_res:
            low_res_count += 1
            entry: dict[str, Any] = {
                "widthPx": w_px,
                "heightPx": h_px,
                "estimatedDpi": estimated_dpi,
            }
            if dpi_basis:
                entry["dpiBasis"] = dpi_basis
            suspects.append(entry)

    suspects.sort(key=lambda s: s["widthPx"] * s["heightPx"])
    return {
        "count": count,
        "minWidthPx": min_width_px,
        "minHeightPx": min_height_px,
        "lowResCount": low_res_count,
        "lowResSuspects": suspects[:MAX_LOW_RES_SAMPLES],
    }


def _strip_pdf_strings_and_comments(text: str) -> str:
    parts: list[str] = []
    length = len(text)
    i = 0
    seg_start = 0
    while i < length:
        ch = text[i]
        if ch == "%":
            if i > seg_start:
                parts.append(text[seg_start:i])
            parts.append(" ")
            while i < length and text[i] not in ("\n", "\r"):
                i += 1
            seg_start = i
            continue
        if ch == "(":
            if i > seg_start:
                parts.append(text[seg_start:i])
            parts.append(" ")
            depth = 1
            i += 1
            while i < length and depth > 0:
                c = text[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                i += 1
            seg_start = i
            continue
        i += 1
    if seg_start < length:
        parts.append(text[seg_start:])
    return "".join(parts)


def _detect_color_spaces(syntax_corpus: str, all_dicts: list[str]) -> list[str]:
    found: list[str] = []

    def add(name: str) -> None:
        if name not in found:
            found.append(name)

    if re.search(r"/DeviceRGB(?![A-Za-z0-9_])", syntax_corpus):
        add("DeviceRGB")
    if re.search(r"/DeviceCMYK(?![A-Za-z0-9_])", syntax_corpus):
        add("DeviceCMYK")
    if re.search(r"/Separation(?![A-Za-z0-9_])(?!\s*/(?:All|None)(?![A-Za-z0-9_]))", syntax_corpus):
        add("Separation")
    if re.search(r"/DeviceN(?![A-Za-z0-9_])", syntax_corpus):
        add("DeviceN")

    has_icc_based = bool(re.search(r"/ICCBased(?![A-Za-z0-9_])", syntax_corpus))
    has_icc_cmyk = False
    has_icc_rgb = False
    if has_icc_based:
        for d in all_dicts:
            if re.search(r"/Type\s*/(?:ObjStm|XRef|Pages|Page)(?![A-Za-z0-9_])", d):
                continue
            if re.search(r"/N\s+4\b", d) and (
                re.search(r"/Length\b", d) or re.search(r"/Alternate\s*/DeviceCMYK(?![A-Za-z0-9_])", d)
            ):
                has_icc_cmyk = True
            elif re.search(r"/N\s+3\b", d) and (
                re.search(r"/Length\b", d) or re.search(r"/Alternate\s*/DeviceRGB(?![A-Za-z0-9_])", d)
            ):
                has_icc_rgb = True

    has_pdfx_cmyk = bool(
        re.search(r"/OutputIntents(?![A-Za-z0-9_])", syntax_corpus)
        and (
            re.search(r"/S\s*/GTS_PDFX(?![A-Za-z0-9_])", syntax_corpus)
            or re.search(r"\b(?:CMYK|FOGRA|JapanColor|SWOP|ISOcoated|CoatedFOGRA)\b", syntax_corpus, re.I)
        )
    )
    if (has_icc_cmyk or has_pdfx_cmyk) and "DeviceCMYK" not in found:
        add("ICCBased-CMYK")
    if has_icc_rgb and "DeviceRGB" not in found:
        add("ICCBased-RGB")
    return found


def _enforce_payload_budget(result: dict[str, Any]) -> dict[str, Any]:
    try:
        encoded = json.dumps(result, ensure_ascii=False)
        if len(encoded) <= MAX_JSON_BYTES:
            return result
        if len(result.get("pageSummary", {}).get("variants") or []) > 2:
            result["pageSummary"]["variants"] = result["pageSummary"]["variants"][:2]
        if len(result.get("imageSummary", {}).get("lowResSuspects") or []) > 2:
            result["imageSummary"]["lowResSuspects"] = result["imageSummary"]["lowResSuspects"][:2]
        if isinstance(result.get("bleedAnalysis"), dict):
            result["bleedAnalysis"].pop("sidesMm", None)
    except (TypeError, ValueError):
        pass
    return result


def inspect_pdf_bytes(data: bytes) -> dict[str, Any]:
    """本地解析 PDF 原始字节流，返回与 preflight_file(inspection=...) 兼容的元数据线索。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return _create_fallback_inspection(0)
    file_size = len(data)
    try:
        header_slice = data[: min(1024, file_size)].decode("latin1")
        tail_slice = data[max(0, file_size - 2048) :].decode("latin1")
        header_idx = header_slice.find("%PDF-")
        is_pdf = 0 <= header_idx <= 16
        ver_match = re.search(r"%PDF-(\d+\.\d+)", header_slice)
        pdf_version = ver_match.group(1)[:12] if ver_match else None
        has_eof = "%%EOF" in tail_slice

        if not is_pdf:
            fallback = _create_fallback_inspection(file_size)
            fallback.update({"readable": True, "isPdf": False, "pdfVersion": None, "hasEof": has_eof})
            return fallback

        raw_text = data.decode("latin1")
        streams, binary_ranges = _scan_streams(raw_text)
        stripped_raw_text = _strip_binary_ranges(raw_text, binary_ranges)

        sorted_streams = sorted(streams, key=lambda s: s["priority"])
        detected_count = len(sorted_streams)
        objstm_count = sum(1 for s in sorted_streams if s["isObjStm"])
        decoded_count = 0
        total_decoded_bytes = 0
        decompressed_chunks: list[str] = []
        objstm_entries: list[dict[str, Any]] = []

        for stream in sorted_streams:
            if decoded_count >= MAX_DECOMPRESSED_STREAMS or total_decoded_bytes >= MAX_TOTAL_OUTPUT_BYTES:
                break
            if stream["hasPredictor"]:
                continue
            input_limit = MAX_OBJSTM_INPUT_BYTES if (stream["isObjStm"] or stream["isXRef"]) else MAX_GENERIC_STREAM_INPUT_BYTES
            if stream["length"] > input_limit:
                continue
            remaining = min(MAX_STREAM_OUTPUT_BYTES, MAX_TOTAL_OUTPUT_BYTES - total_decoded_bytes)
            if remaining <= 0:
                break
            inflated = _inflate_flate_stream(bytes(data[stream["dataStart"] : stream["dataEnd"]]), remaining)
            if not inflated:
                continue
            decoded_count += 1
            total_decoded_bytes += len(inflated)
            decoded_text = inflated.decode("latin1")
            if stream["isObjStm"]:
                parsed = _parse_objstm_entries(decoded_text, stream["first"], stream["count"])
                if parsed:
                    objstm_entries.extend(parsed)
                else:
                    decompressed_chunks.append(decoded_text)
            else:
                decompressed_chunks.append(decoded_text)

        object_map: dict[int, str] = {}
        anonymous_blocks: list[str] = []
        last_end = 0
        matched_any = False
        for m in _OBJ_RE.finditer(stripped_raw_text):
            matched_any = True
            object_map[int(m.group(1))] = m.group(3)
            last_end = m.end()

        if not matched_any:
            anonymous_blocks.append(stripped_raw_text)
        elif last_end < len(stripped_raw_text):
            anonymous_blocks.append(stripped_raw_text[last_end:])

        for entry in objstm_entries:
            object_map[entry["objNum"]] = entry["text"]
        anonymous_blocks.extend(decompressed_chunks)

        pages_nodes: dict[int, dict[str, Any]] = {}
        pages_list: list[dict[str, Any]] = []
        page_objects: dict[int, dict[str, Any]] = {}
        loose_pages: list[dict[str, Any]] = []
        image_dicts: list[str] = []
        all_dicts: list[str] = []
        catalog_pages_ref: int | None = None
        max_pages_count = 0

        def inspect_block(text: str, obj_num: int | None) -> None:
            nonlocal catalog_pages_ref, max_pages_count
            for d in _extract_top_dictionaries(text):
                all_dicts.append(d)
                if re.search(r"/Type\s*/Catalog(?![A-Za-z0-9_])", d):
                    ref_m = re.search(r"/Pages\s+(\d+)\s+\d+\s+R", d)
                    if ref_m:
                        catalog_pages_ref = int(ref_m.group(1))
                elif re.search(r"/Type\s*/Pages(?![A-Za-z0-9_])", d):
                    count_m = re.search(r"/Count\s+(\d+)\b", d)
                    cnt = int(count_m.group(1)) if count_m else 0
                    if cnt > max_pages_count and cnt <= 100000:
                        max_pages_count = cnt
                    node = {
                        "objNum": obj_num,
                        "parent": _parse_parent_ref(d),
                        "count": cnt,
                        "kids": _parse_kids_refs(d),
                        "media": _parse_box_from_text(d, "MediaBox"),
                        "crop": _parse_box_from_text(d, "CropBox"),
                        "rotate": _parse_rotate(d),
                    }
                    if obj_num is not None:
                        pages_nodes[obj_num] = node
                    pages_list.append(node)
                elif re.search(r"/Type\s*/Page(?![A-Za-z0-9_])", d):
                    page = _parse_page_dict(d, obj_num)
                    if obj_num is not None:
                        page_objects[obj_num] = page
                    else:
                        loose_pages.append(page)
                elif re.search(r"/Subtype\s*/Image(?![A-Za-z0-9_])", d):
                    image_dicts.append(d)

        for obj_num, body in object_map.items():
            inspect_block(body, obj_num)
        for block in anonymous_blocks:
            inspect_block(block, None)

        default_pages_node = next(
            (n for n in pages_list if n["media"] or n["crop"] or n["rotate"] is not None),
            None,
        )

        def resolve_inherited(page: dict[str, Any]) -> None:
            cur_parent = page["parent"]
            visited: set[int] = set()
            hops = 0
            while cur_parent is not None and hops < 16 and cur_parent not in visited:
                visited.add(cur_parent)
                pnode = pages_nodes.get(cur_parent)
                if not pnode:
                    break
                if not page["media"] and pnode["media"]:
                    page["media"] = pnode["media"]
                if not page["crop"] and pnode["crop"]:
                    page["crop"] = pnode["crop"]
                if page["rotate"] is None and pnode["rotate"] is not None:
                    page["rotate"] = pnode["rotate"]
                cur_parent = pnode["parent"]
                hops += 1
            if default_pages_node:
                if not page["media"] and default_pages_node["media"]:
                    page["media"] = default_pages_node["media"]
                if not page["crop"] and default_pages_node["crop"]:
                    page["crop"] = default_pages_node["crop"]
                if page["rotate"] is None and default_pages_node["rotate"] is not None:
                    page["rotate"] = default_pages_node["rotate"]
            if page["rotate"] is None:
                page["rotate"] = 0

        for page in page_objects.values():
            resolve_inherited(page)
        for page in loose_pages:
            resolve_inherited(page)

        ordered_pages: list[dict[str, Any]] = []
        placed: set[int] = set()
        child_pages_set = {
            kid for node in pages_nodes.values() for kid in node["kids"] if kid in pages_nodes
        }
        root_nodes = sorted(
            (n for n in pages_nodes.values() if n["objNum"] not in child_pages_set),
            key=lambda n: n["count"],
            reverse=True,
        )
        visited_nodes: set[int] = set()

        def traverse_kids(node: dict[str, Any] | None) -> None:
            if not node or node["objNum"] in visited_nodes:
                return
            visited_nodes.add(node["objNum"])
            for kid in node["kids"]:
                if kid in pages_nodes:
                    traverse_kids(pages_nodes[kid])
                elif kid in page_objects and kid not in placed:
                    ordered_pages.append(page_objects[kid])
                    placed.add(kid)

        catalog_root = pages_nodes.get(catalog_pages_ref) if catalog_pages_ref is not None else None
        if catalog_root:
            traverse_kids(catalog_root)
        else:
            for root in root_nodes:
                traverse_kids(root)

        if not ordered_pages:
            for obj_num, page in page_objects.items():
                if obj_num not in placed:
                    ordered_pages.append(page)
                    placed.add(obj_num)
            ordered_pages.extend(loose_pages)

        full_corpus = "\n".join([*object_map.values(), *anonymous_blocks])
        syntax_corpus = _strip_pdf_strings_and_comments(full_corpus)

        declared_count = (
            catalog_root["count"]
            if (catalog_root and 0 < catalog_root["count"] <= 100000)
            else max_pages_count
        )
        if declared_count > len(ordered_pages):
            page_count: int | None = declared_count
        elif ordered_pages:
            page_count = len(ordered_pages)
        else:
            page_count = declared_count or None

        first_page = ordered_pages[0] if ordered_pages else None
        boxes = (
            {
                "media": first_page["media"],
                "crop": first_page["crop"],
                "trim": first_page["trim"],
                "bleed": first_page["bleed"],
            }
            if first_page
            else {
                "media": _parse_box_from_text(full_corpus, "MediaBox"),
                "crop": _parse_box_from_text(full_corpus, "CropBox"),
                "trim": _parse_box_from_text(full_corpus, "TrimBox"),
                "bleed": _parse_box_from_text(full_corpus, "BleedBox"),
            }
        )
        first_page_rotate = first_page["rotate"] if first_page else 0

        page_summary = _summarize_pages(ordered_pages)
        bleed_analysis = _compute_bleed_analysis(ordered_pages, boxes)
        ref_metrics = (
            _compute_page_metrics(first_page)
            if first_page
            else (
                _compute_page_metrics(
                    {
                        "trim": boxes["trim"],
                        "crop": boxes["crop"],
                        "media": boxes["media"],
                        "rotate": first_page_rotate,
                    }
                )
                if (boxes["trim"] or boxes["media"])
                else None
            )
        )
        image_summary = _summarize_images(image_dicts, ref_metrics)
        color_spaces = _detect_color_spaces(syntax_corpus, all_dicts)
        encrypted = bool(
            re.search(r"/Encrypt(?![A-Za-z0-9_])", syntax_corpus)
            or re.search(r"/Encrypt(?![A-Za-z0-9_])", stripped_raw_text)
        )
        font_embedding = "embedded" if re.search(r"/FontFile(?:2|3)?(?![A-Za-z0-9_])", syntax_corpus) else "unknown"
        regex_img_count = len(re.findall(r"/Subtype\s*/Image(?![A-Za-z0-9_])", syntax_corpus))
        image_count = max(image_summary["count"], regex_img_count)
        if image_summary["count"] < image_count:
            image_summary["count"] = image_count

        has_transparency = bool(
            re.search(r"/SMask(?![A-Za-z0-9_])(?!\s*/None(?![A-Za-z0-9_]))", syntax_corpus)
            or re.search(r"/(?:ca|CA)\s+0?\.\d+", syntax_corpus)
        )
        has_overprint = bool(re.search(r"/(?:OP|op)(?![A-Za-z0-9_])(?!\s+false\b)", syntax_corpus))

        result: dict[str, Any] = {
            "readable": True,
            "isPdf": True,
            "pdfVersion": pdf_version,
            "pageCount": page_count,
            "encrypted": encrypted,
            "hasEof": has_eof,
            "boxes": boxes,
            "firstPageRotate": first_page_rotate,
            "colorSpaces": color_spaces,
            "fontEmbedding": font_embedding,
            "imageCount": image_count,
            "hasTransparency": has_transparency,
            "hasOverprint": has_overprint,
            "compressedStreams": {
                "detected": detected_count,
                "decoded": decoded_count,
                "objStmCount": objstm_count,
            },
            "pageSummary": page_summary,
            "bleedAnalysis": bleed_analysis,
            "imageSummary": image_summary,
            "fileSizeBytes": file_size,
        }
        return _enforce_payload_budget(result)
    except Exception:  # noqa: BLE001 — 畸形输入兜底，绝不向外抛异常
        return _create_fallback_inspection(file_size)


def inspect_pdf_file(path: Path) -> dict[str, Any]:
    """读取本地 PDF 文件并执行有界深度元信息扫描。"""
    try:
        data = path.read_bytes()
    except OSError:
        return _create_fallback_inspection(0)
    return inspect_pdf_bytes(data)
