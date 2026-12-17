# services/document-service/src/pdrd_document_service/infrastructure/pdf/row_anchor.py

"""Уточнение автоматически поставленной рамки по двум признакам строки спецификации."""

import re
from collections import defaultdict

from pdrd_document_service.domain.pdf import PdfNormalizedBoundingBox
from pdrd_document_service.infrastructure.pdf.sheet_reading import build_reading

_POSITION = re.compile(r"\b(?:позиц(?:ия|ии|ию)|поз\.)\s*№?\s*(\d+)(?![\w./–-])", re.I)


def _rows(regions):
    """Индексирует самостоятельные строки с однозначным номером и названием."""
    by_row = defaultdict(list)
    for r in regions:
        if r["kind"] == "specification" and r["quality"] == "read":
            by_row[r["row_id"]].append(r)
    result = defaultdict(list)
    for row in by_row.values():
        positions = [
            r
            for r in row
            if re.fullmatch(r"поз(?:иция|\.)?", r.get("header", ""), re.I)
        ]
        if len(positions) == 1:
            result[positions[0]["text"]].append(row)
    return result


def _bounds(cells):
    """Возвращает видимую рамку без повторного поворота."""
    return PdfNormalizedBoundingBox(
        **{
            axis: round(fn(r["bbox"][axis] for r in cells))
            for axis, fn in (
                ("x_min", min),
                ("y_min", min),
                ("x_max", max),
                ("y_max", max),
            )
        }
    )


def automatic_regions(page, annotation, cache):
    """Меняет только проекцию автоматического экспорта. Не корректирует ручную редакцию."""
    old = annotation.regions
    if (
        not annotation.align_specification
        or annotation.origin != "vlm"
        or annotation.callout_box
    ):
        return old
    positions = list(dict.fromkeys(_POSITION.findall(annotation.title)))
    if not positions or len(positions) != len(old):
        return old
    if "rows" not in cache:
        cache["rows"] = _rows(
            build_reading(page, annotation.page_number, "export")["regions"]
        )
    result = []
    text = annotation.content.casefold()
    for pos, original in zip(positions, old, strict=True):
        matches = cache["rows"].get(pos, ())
        if len(matches) != 1:
            return old
        row = matches[0]
        names = [r for r in row if "наименован" in r.get("header", "").casefold()]
        if len(names) != 1:
            return old
        words = re.findall(r"[а-яёa-z]{5,}", names[0]["text"].casefold())
        if not words or not re.search(r"\b" + re.escape(words[0]) + r"\b", text):
            return old
        bound = _bounds(row)
        if original.y_max > bound.y_min and original.y_min < bound.y_max:
            result.append(original)
            continue
        if re.search(r"единиц\w* измерен", annotation.title, re.I):
            cells = [r for r in row if r.get("unit")]
            if len(cells) != 1:
                return old
        else:
            cells = [
                r
                for r in row
                if r in names or (len(r["text"]) > 4 and r["text"].casefold() in text)
            ]
        result.append(_bounds(cells))
    return tuple(result)
