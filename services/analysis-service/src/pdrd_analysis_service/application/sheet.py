# services/analysis-service/src/pdrd_analysis_service/application/sheet.py

"""Адреса наблюдений действуют только для текущей страницы и редакции документа."""

import logging
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Protocol

from pdrd_analysis_service.domain.image_crop import ImageCrop

logger = logging.getLogger(__name__)


class SheetReader(Protocol):
    """Порт доступа к карте и детальному рендеру в Document Service."""

    async def read(
        self, digest: str, page: int, regions: tuple[dict, ...]
    ) -> dict | None:
        """Получает привязанные к одному обзору области без повторной передачи оригинала."""
        ...


@dataclass
class Sheet:
    """Изолированное состояние одного этапа. Не хранится в глобальном кэше приложения."""

    layout: dict
    digest: str
    reader: SheetReader
    addresses: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)
    bounds: dict = field(default_factory=dict)
    omitted: dict = field(default_factory=dict)

    def __post_init__(self):
        """Сопоставляет краткий адрес с полным идентификатором в пределах редакции."""
        for i, row in enumerate(self.layout["regions"], 1):
            self.addresses[f"p{self.layout['page_number']}r{i}"] = row

    async def crops(self, regions):
        """Переносит округлённые пиксельные границы вырезок в систему видимого листа."""
        response = await self.reader.read(
            self.digest, self.layout["page_number"], tuple(regions)
        )
        if (
            not response
            or response.get("page_id") != self.layout["page_id"]
            or len(response.get("images", [])) != len(regions)
        ):
            return ()
        for image, box in zip(response["images"], response["bounds"], strict=True):
            self.bounds[sha256(image).hexdigest()] = box
        return tuple(
            ImageCrop(image, **box)
            for image, box in zip(response["images"], response["bounds"], strict=True)
        )


current_sheet: ContextVar[Sheet | None] = ContextVar("current_sheet", default=None)


@asynccontextmanager
async def use_sheet(reader, image, page):
    """Старые PNG и CAD остаются на штатном пути, подмена страницы отклоняется."""
    sheet = None
    tag = b"tEXtPDRD-Sheet\x00v1/"
    if reader and image and tag in image[:128]:
        digest = sha256(image).hexdigest()
        layout = await reader.read(digest, page, ())
        if (
            layout
            and layout.get("schema") == "pdrd.sheet.v1"
            and layout.get("page_number") == page
            and (
                tag + layout["page_id"].encode() in image[:128]
                and layout["page_id"] == f"{layout['revision'][:16]}-p{page}"
            )
        ):
            sheet = Sheet(layout, digest, reader)
        else:
            logger.warning(
                "sheet_reading_unavailable page=%s reason=expired_or_mismatch", page
            )
    token = current_sheet.set(sheet)
    try:
        yield sheet
    finally:
        current_sheet.reset(token)


def page_input(text):
    """Координаты следуют за адресом. Внешний контекст и альтернативы остаются отдельно."""
    sheet = current_sheet.get()
    if not sheet:
        return text
    if not sheet.addresses:
        if not sheet.layout.get("rasters"):
            return text
        return (
            f"Растровый лист {sheet.layout['page_id']}. Исходные растры в пикселях и границы на листе "
            f"(0…1000 от левого верхнего угла): {sheet.layout['rasters']}. "
            "Текстовый слой не привязан к областям. Проверяй подписи по изображению, "
            "не считай отсутствие распознанной подписи отсутствием объекта.\n" + text
        )
    lines = [
        f"Карта листа {sheet.layout['page_id']}, штамп {sheet.layout.get('sheet') or 'не определён'}. "
        "Адрес, зона, границы x1 y1 x2 y2 от левого верхнего угла (0..1000), текст. "
        "t/r/c — таблица, строка и столбец. ? — ненадёжное чтение."
    ]
    for key, r in sheet.addresses.items():
        location = r["kind"]
        if "row_id" in r:
            location += (
                " "
                + r["row_id"].rsplit("-t", 1)[1].replace("-r", "/")
                + "/"
                + str(r["column_id"])
            )
        val = sheet.details.get(key)
        if val is None:
            val = r["text"] if r["quality"] == "read" else "? " + r["original"]
        coords = " ".join(
            str(round(r["bbox"][k])) for k in ("x_min", "y_min", "x_max", "y_max")
        )
        lines.append(f"{key} {location} {coords} | {val}")
    extra = re.search(
        r"(?m)^(?:=== РЕЛЕВАНТНЫЙ КОНТЕКСТ |\[DOCLING_|\[CAD_|=== CAD)", text
    )
    if extra:
        lines.append(text[extra.start() :])
    if sheet.layout.get("rasters"):
        lines.append(
            "Растровые области: "
            + str(sheet.layout["rasters"])
            + ". При недостаточной детализации зафиксируй ограничение, не нарушение."
        )
    return "\n".join(lines)


def reading_instruction(*, check=False):
    """Обязательная политика чтения добавляется после пользовательского шаблона."""
    sheet = current_sheet.get()
    if not sheet:
        return ""
    if not sheet.addresses:
        return (
            "\nНе достраивай невидимые символы. Не выдавай артефакты OCR за ошибку проекта. "
            "При недостаточной детализации сообщи об ограничении в сводке. "
            "Указывай области только реально различимых объектов, не придумывай адресов строк."
        )
    return (
        "\nНе достраивай невидимые символы. Не выдавай ошибки OCR, SHX, скрытого слоя или обрезки за дефект. "
        "Не переноси слова из margin и stamp в абзац или схему. Геодезические отметки не обозначения. "
        "Легенда, экспликация и каждая ячейка независимы. Не считай отсутствующим поле за границей вырезки. "
        "Сомнительный текст с ? не является доказательством. Обзор не доказывает мелкие индексы. "
        "Различай условия и подразделы для производственных и непроизводственных объектов. "
        "Таблица по ссылке может быть на другом листе. Конец страницы не означает конец мысли. "
        "Служебные коды CAD, порядок строк и пробелы текстового слоя не доказывают опечатку. "
        "Используй полные короткие цитаты, без обрыва слов. Адреса p…r… не помещай в комментарий."
        + (
            " Для каждого замечания заполни observations адресами p…r… из карты и точными подстроками без пересказа, "
            "для противоречия на листе обязательны два разных адреса. ambiguous=true означает сомнение в чтении. "
            "Если доказательств нет, пропусти замечание."
            if check
            else ""
        )
    )
