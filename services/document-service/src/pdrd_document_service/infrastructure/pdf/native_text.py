# services/document-service/src/pdrd_document_service/infrastructure/pdf/native_text.py

"""Исходный текст PDF и AutoCAD SHX с геометрией, без OCR и пользовательских замечаний."""

import re
from collections import Counter

import fitz


def shx_spans(page: fitz.Page) -> list[dict]:
    """Читает только подписи AutoCAD SHX; комментарии Review не становятся текстом проекта."""
    native = page.get_text("words", sort=True)
    spans, seen = [], set()
    for annotation in page.annots() or ():
        info = annotation.info
        if info.get("title", "").casefold() != "autocad shx text":
            continue
        text = info.get("content", "").strip()
        box = fitz.Rect(annotation.rect)
        if not text or box.is_empty or box.is_infinite:
            continue
        key = (text, tuple(box))
        if key in seen:
            continue
        seen.add(key)
        # Дублирующий текстовый слой не считается вторым независимым объектом.
        covered = " ".join(
            str(word[4]) for word in native if box.contains(fitz.Rect(word[:4]))
        )
        if re.sub(r"\s+", "", covered) == re.sub(r"\s+", "", text):
            continue
        visual = box * page.rotation_matrix if page.rotation else box
        spans.append(
            {
                "text": text,
                "bbox": tuple(box),
                "visual_bbox": tuple(visual),
                "xref": annotation.xref,
            }
        )
    return sorted(
        spans,
        key=lambda span: (round(span["visual_bbox"][1], 1), span["visual_bbox"][0]),
    )


def _separate_frame(page: fitz.Page, text: str) -> str:
    """Выносит вертикальные реквизиты за абзацы только при отдельной полосе рамки."""
    if page.rotation or not re.search(r"подп|инв\.|взам", text, re.I):
        return text
    lines = [
        line
        for block in page.get_text("dict", flags=0)["blocks"]
        for line in block.get("lines", ())
        if any(s["text"].strip() for s in line["spans"])
    ]
    frame, body = [], []
    for line in lines:
        value = "".join(s["text"] for s in line["spans"]).strip()
        if (
            abs(line["dir"][1]) > 0.98
            and line["bbox"][2] <= page.rect.width * 0.12
            and re.search(r"подп|инв\.?|взам|согласован", value, re.I)
        ):
            frame.append((line["bbox"][2], value))
        else:
            body.append(line["bbox"][0])
    if not frame or not body or max(frame)[0] >= min(body):
        return text
    clip = fitz.Rect(page.rect)
    clip.x0 = (max(frame)[0] + min(body)) / 2
    main = page.get_text("text", sort=True, clip=clip)
    result = page.get_text("text", flags=0, clip=clip) + "".join(
        value for _, value in frame
    )
    # Пограничные глифы PDF не должны исчезать или удваиваться при отсечении полосы.
    if Counter("".join(page.get_text("text", flags=0).split())) != Counter(
        "".join(result.split())
    ):
        return text
    return main.rstrip() + "\n[Рамка листа]\n" + "\n".join(value for _, value in frame)


def native_text(
    page: fitz.Page, *, spans: list[dict] | None = None, separate_frame: bool = False
) -> str:
    """Добавляет все исходные SHX-подписи к обычному тексту, не переписывая PDF."""
    text = page.get_text("text", sort=True)
    if separate_frame:
        text = _separate_frame(page, text)
    spans = shx_spans(page) if spans is None else spans
    return text + ("\n" + "\n".join(span["text"] for span in spans) if spans else "")


def cell_text(page: fitz.Page, box, spans: list[dict], *, visual: bool = False) -> str:
    """Связывает исходную подпись с ячейкой лишь при геометрическом покрытии её центра."""
    if box is None:
        return ""
    region = fitz.Rect(box)
    values = []
    for span in spans:
        source = fitz.Rect(span["visual_bbox"] if visual else span["bbox"])
        overlap = source & region
        if source.get_area() > 0 and overlap.get_area() / source.get_area() >= 0.8:
            reading_box = fitz.Rect(span["visual_bbox"])
            values.append((reading_box.y0, reading_box.x0, span["text"]))
    return "\n".join(value[2] for value in sorted(values))
