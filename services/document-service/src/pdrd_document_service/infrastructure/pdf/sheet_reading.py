# services/document-service/src/pdrd_document_service/infrastructure/pdf/sheet_reading.py

"""Чтение физических областей PDF до нормализации текста. Начало осей слева вверху."""

import itertools
import re
from bisect import bisect_right
from collections import defaultdict
from hashlib import sha256

import fitz

from pdrd_document_service.infrastructure.pdf.native_text import shx_spans

_BOX_KEYS = ("x_min", "y_min", "x_max", "y_max")
_STAMP = re.compile(
    r"инв\.?\s*(?:№|N|подл)|подп\.?\s*и\s*дата|взам\.?\s*инв|согласовано|№\s*кат", re.I
)
_DATE = re.compile(r"\d{1,2}[./]\d{1,2}[./](?:\d{2}|\d{4})")
_CODE = re.compile(r"[А-ЯA-Z]{1,4}\d{1,5}(?:[-.]\d+)*")
_LEVEL = re.compile(r"(?:[+−±-]?\d{1,4}[.,]\d{2,3}|(?:абс|отм)\.?\s*\d+[.,]\d+)", re.I)


def geometry(page):
    """Матрицы связывают координаты PyMuPDF без поворота и видимый лист 0..1000."""
    w, h = page.rect.width, page.rect.height
    transform = page.rotation_matrix * fitz.Matrix(1000 / w, 1000 / h)
    return {
        "media_box": list(page.mediabox),
        "crop_box": list(page.cropbox),
        "rotation": page.rotation,
        "width": w,
        "height": h,
        "page_to_normal": list(transform),
        "normal_to_page": list(~transform),
        "pdf_to_page": list(page.transformation_matrix),
        "page_to_pdf": list(~page.transformation_matrix),
        "axes": "top-left+x-right+y-down",
    }


def cell_value(parts):
    """Собирает ячейку, различая нижнюю строку, соседнее число и верхний индекс."""
    if len(parts) == 2:
        (a, t), (b, n) = sorted(parts, key=lambda p: p[0][0])
        h = a[3] - a[1]
        if (
            t.rstrip().endswith(("м", "m"))
            and n in ("2", "3")
            and h > 0
            and -0.25 * h <= b[0] - a[2] <= 0.65 * h
            and 0.18 * h < a[3] - b[3] < 1.25 * h
            and b[3] >= a[1] - 0.25 * h
        ):
            return t.rstrip() + ("²" if n == "2" else "³")
    return " ".join(
        t for _, t in sorted(parts, key=lambda x: (round(x[0][1] / 4), x[0][0]))
    )


def _merged(values):
    result = []
    for val in sorted(values):
        if not result or val - result[-1] > 2:
            result.append(val)
    return result


def _lines(page, drawings):
    """Группирует прямые в видимой системе, включая разбитые границы таблиц."""
    horizontal = defaultdict(list)
    vert = []
    matrix = page.rotation_matrix
    for path in drawings:
        for item in path["items"]:
            if item[0] == "l":
                edges = [(item[1] * matrix, item[2] * matrix)]
            elif item[0] == "re":
                box = item[1] * matrix
                edges = [
                    (box.tl, box.tr),
                    (box.bl, box.br),
                    (box.tl, box.bl),
                    (box.tr, box.br),
                ]
            else:
                continue
            for s, t in edges:
                if abs(t.x - s.x) < 0.6 and abs(t.y - s.y) > 8:
                    vert.append((s.x, *sorted((s.y, t.y))))
                if abs(t.y - s.y) < 0.6 and abs(t.x - s.x) > 6:
                    horizontal[round(s.y)].append(tuple(sorted((s.x, t.x))))
    runs = defaultdict(list)
    for y, pairs in horizontal.items():
        ends = []
        for a, b in sorted(pairs):
            if ends and a <= ends[-1][1] + 2:
                ends[-1][1] = max(ends[-1][1], b)
            else:
                ends.append([a, b])
        for a, b in ends:
            if b - a > 80:
                runs[(round(a / 3), round(b / 3))].append((a, b, y))
    return runs, vert


def _tables(page, words, drawings):
    runs, vertical = _lines(page, drawings)
    tables = []
    for lines in runs.values():
        if len(lines) < 3:
            continue
        a, b, _ = lines[0]
        ys = _merged(y for _, _, y in lines)
        if (
            len(ys) < 3
            or ys[-1] - ys[0] < 20
            or max(j - i for i, j in itertools.pairwise(ys)) > page.rect.height * 0.28
        ):
            continue
        relevant = [
            (x, y, z)
            for x, y, z in vertical
            if a + 2 < x < b - 2 and z >= ys[0] and y <= ys[-1]
        ]
        xs = _merged(
            [a, b]
            + [x for x, y, z in relevant if z - y >= min(20, (ys[-1] - ys[0]) / 3)]
        )
        if not 3 <= len(xs) <= 55:
            continue
        header = " ".join(
            t
            for (left, top, r, bottom), t, _ in words
            if a < (left + r) / 2 < b and ys[0] - 40 < (top + bottom) / 2 <= ys[1] + 3
        )
        slim = re.sub(r"\W", "", header).lower()
        kind = "table"
        if "экспликац" in slim:
            kind = "inventory"
        elif "условныеобознач" in slim:
            kind = "legend"
        elif "наименован" in slim and (
            "позиц" in slim or "марка" in slim or "единиц" in slim
        ):
            kind = "specification"
        elif "подп" in slim and ("дата" in slim or "лист" in slim):
            kind = "stamp"
        if kind == "table" and ys[0] > 0.78 * page.rect.height:
            marks = {
                t.lower().strip(". ")
                for (left, top, r, bottom), t, _ in words
                if a < (left + r) / 2 < b and ys[0] <= (top + bottom) / 2 <= ys[-1]
            }
            if "лист" in marks and ("изм" in marks or "подп" in marks):
                kind = "stamp"
        tables.append((kind, xs, ys, relevant))
    return sorted(tables, key=lambda table: (table[2][0], table[1][0]))


def _native(page, spans):
    """Сохраняет роль видимых и невидимых строк. Дубли снимаются только в том же месте."""
    matrix = page.rotation_matrix
    hidden = [
        fitz.Rect(t["bbox"]) * matrix
        for t in page.get_texttrace()
        if t["type"] == 3 or t.get("opacity") == 0
    ]
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", ()):
            parts = [
                (tuple(fitz.Rect(s["bbox"]) * matrix), s["text"].strip())
                for s in line["spans"]
                if s["text"].strip()
            ]
            if not parts:
                continue
            rect = fitz.Rect(line["bbox"]) * matrix
            source = (
                "hidden"
                if any(h.contains((rect.tl + rect.br) * 0.5) for h in hidden)
                else "pdf"
            )
            if len(parts) == 2 and cell_value(parts).endswith(("³", "²")):
                yield tuple(rect), cell_value(parts), source
            else:
                yield (
                    tuple(rect),
                    "".join(s["text"] for s in line["spans"]).strip(),
                    source,
                )
    for span in spans:
        yield span["visual_bbox"], span["text"].strip(), "shx"


def _role(box, text, w, h, drawing):
    a, b, c, d = box
    if a < 0.14 * w and ((d - b > c - a and a < 0.085 * w) or _STAMP.search(text)):
        return "margin"
    if (
        b > 0.83 * h
        and a > 0.55 * w
        and (
            drawing
            or _DATE.fullmatch(text)
            or re.match(r"подп|разраб|пров\.|дата|лист\b|шифр", text, re.I)
        )
    ):
        return "stamp"
    if _LEVEL.fullmatch(text):
        return "level"
    if re.match(r"примечани", text, re.I):
        return "note"
    if re.match(r"^(?:[Ø⌀∅]|%%[cC]|DN|Ду|L=)\s*[\d.,]+", text):
        return "dimension"
    if _CODE.fullmatch(text) or re.fullmatch(r"\d+(?:\.\d+){2,4}", text):
        return "callout"
    return "drawing" if drawing else "body"


def build_reading(page, number, revision, *, spans=None, drawings=None):
    """Создаёт адреса строк и ячеек независимо от порядка объектов в файле."""
    g = geometry(page)
    w, h = g["width"], g["height"]
    page_id = f"{revision[:16]}-p{number}"
    raw = sorted(
        _native(page, shx_spans(page) if spans is None else spans),
        key=lambda r: (r[2] == "hidden", r[0][1], r[0][0]),
    )
    words = []
    seen = set()
    for box, text, src in raw:
        key = tuple(round(x) for x in box), text
        if key not in seen and text:
            seen.add(key)
            words.append((box, text, src))
    drawing = any(src == "shx" for _, _, src in words)
    tables = _tables(page, words, page.get_drawings() if drawings is None else drawings)
    cells = defaultdict(list)
    regions = []

    def normalized(box):
        return dict(
            zip(
                _BOX_KEYS,
                (
                    max(0, min(1000, round(v * 1000 / s, 3)))
                    for v, s in zip(box, (w, h, w, h), strict=True)
                ),
                strict=True,
            )
        )

    def append(box, original, text, kind, src, **fields):
        bbox = normalized(box)
        identity = f"{page_id}|{kind}|{bbox}|{original}"
        rid = "r" + sha256(identity.encode()).hexdigest()[:12]
        state = "read"
        if src == "shx":
            # Управляющие последовательности относятся только к слою AutoCAD.
            text = re.sub(
                r"%%([cdp])",
                lambda m: {"c": "Ø", "d": "°", "p": "±"}[m[1].lower()],
                text,
                flags=re.I,
            )
            if kind == "stamp" and re.search(r"([\w./-]{6,}).*\1", text):
                state = "uncertain"
        if src == "hidden" or (
            src == "shx"
            and kind == "legend"
            and (
                _CODE.fullmatch(text) or re.search(r"(\w{5,}\s+\w{5,}).*\1", text, re.I)
            )
        ):
            state = "uncertain"
        regions.append(
            dict(
                region_id=rid,
                kind=kind,
                bbox=bbox,
                original=original,
                text=text,
                source=src,
                quality=state,
                **fields,
            )
        )

    for box, text, src in words:
        x = (box[0] + box[2]) / 2
        y = (box[1] + box[3]) / 2
        for nt, (_, xs, ys, _) in enumerate(tables):
            if xs[0] <= x < xs[-1] and ys[0] <= y < ys[-1] and src != "hidden":
                row = bisect_right(ys, y) - 1
                col = bisect_right(xs, x) - 1
                cells[(nt, row, col)].append((box, text, src))
                break
        else:
            append(box, text, text, _role(box, text, w, h, drawing), src)
    headers = {}
    for (nt, row, col), pieces in sorted(cells.items()):
        role, xs, ys, rules = tables[nt]
        tid = f"{page_id}-t{nt}"
        value = cell_value([(b, s) for b, s, _ in pieces])
        if row == 0:
            headers[nt, col] = value
        if (_DATE.fullmatch(value) or re.fullmatch(r"Лист\s*\d+", value, re.I)) and ys[
            row
        ] > 0.8 * h:
            role = "stamp"
        mid = (ys[row] + ys[row + 1]) / 2
        lo = hi = col
        while lo and not any(
            abs(x - xs[lo]) < 2 and y <= mid <= z for x, y, z in rules
        ):
            lo -= 1
        while hi + 2 < len(xs) and not any(
            abs(x - xs[hi + 1]) < 2 and y <= mid <= z for x, y, z in rules
        ):
            hi += 1
        src = "shx" if any(k == "shx" for _, _, k in pieces) else "pdf"
        append(
            (xs[col], ys[row], xs[col + 1], ys[row + 1]),
            " ".join(s for _, s, _ in pieces),
            value,
            role,
            src,
            table_id=tid,
            row_id=f"{tid}-r{row}",
            column_id=col,
            header=headers.get((nt, col), ""),
            column_span=[lo, hi],
            unit=value if re.fullmatch(r"м[²³]?|шт\.?|кг|мм|т", value, re.I) else "",
        )
    regions.sort(key=lambda r: (r["bbox"]["y_min"], r["bbox"]["x_min"], r["region_id"]))
    stamps = [r for r in regions if r["kind"] == "stamp"]
    stamp_top = min(
        (r["bbox"]["y_min"] for r in stamps if r["text"].lower() == "лист"),
        default=1001,
    )
    if 820 < stamp_top < 1000:
        for r in regions:
            if r["kind"] == "body" and r["bbox"]["y_min"] >= stamp_top - 2:
                r["kind"] = "stamp"
        stamps = [r for r in regions if r["kind"] == "stamp"]
    sheet = next(
        (
            r["text"]
            for r in stamps
            if re.fullmatch(r"\d{1,3}", r["text"])
            and any(
                p["text"].lower() == "лист"
                and abs(p["bbox"]["x_min"] - r["bbox"]["x_min"]) < 18
                and 0 < r["bbox"]["y_min"] - p["bbox"]["y_min"] < 50
                for p in stamps
            )
        ),
        None,
    )
    sheet = next(
        (m[1] for r in stamps if (m := re.fullmatch(r"Лист\s*(\d+)", r["text"], re.I))),
        sheet,
    )
    rasters = [
        {
            "width": r["width"],
            "height": r["height"],
            "bbox": normalized(fitz.Rect(r["bbox"]) * page.rotation_matrix),
        }
        for r in page.get_image_info()
        if fitz.Rect(r["bbox"]).get_area() > 0.15 * w * h
    ]
    return {
        "schema": "pdrd.sheet.v1",
        "revision": revision,
        "page_number": number,
        "page_id": page_id,
        "sheet": sheet,
        "geometry": g,
        "regions": regions,
        "rasters": rasters,
    }
