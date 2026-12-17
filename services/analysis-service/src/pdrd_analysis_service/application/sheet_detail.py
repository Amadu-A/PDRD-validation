# services/analysis-service/src/pdrd_analysis_service/application/sheet_detail.py

"""Адресное чтение неоднозначных обозначений по оригиналу, без регулярной сетки плиток."""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass

from pdrd_analysis_service.application.ports.vision_model import (
    StructuredVisionModel,
    VisionModelError,
)
from pdrd_analysis_service.application.prompt_catalog import (
    instruction,
    instruction_available,
)
from pdrd_analysis_service.application.sheet import current_sheet, reading_instruction

logger = logging.getLogger(__name__)


def cover(rows, margin=3):
    """Охватывает группу ячеек с небольшим полем; координаты в системе всего листа."""
    result = {}
    for axis in ("x", "y"):
        lo, hi = axis + "_min", axis + "_max"
        result[lo] = max(0, min(r["bbox"][lo] for r in rows) - margin)
        result[hi] = min(1000, max(r["bbox"][hi] for r in rows) + margin)
    return result


@dataclass(frozen=True, slots=True)
class LegendReader:
    """Уточняет один столбец обозначений без смешивания с текстом соседних строк."""

    vision_model: StructuredVisionModel

    async def clarify(self, check_cancellation=None):
        """Читает один фрагмент на спорную таблицу, не подсказывая модели результат SHX."""
        sheet = current_sheet.get()
        if not sheet:
            return
        if not instruction_available("graphics.legend"):
            logger.info(
                "legend_unavailable page=%s reason=legacy_snapshot",
                sheet.layout["page_number"],
            )
            return
        tables = defaultdict(dict)
        for address, r in sheet.addresses.items():
            if r["kind"] == "legend" and r["quality"] == "uncertain":
                tables[r["table_id"]][address] = r
        for table_id, targets in tables.items():
            if check_cancellation:
                await check_cancellation()
            page = sheet.layout["page_number"]
            rows = [
                r
                for r in sheet.addresses.values()
                if r.get("row_id") in {t["row_id"] for t in targets.values()}
            ]
            codes = {
                k: r
                for k, r in targets.items()
                if r["column_id"] == 0
                and re.fullmatch(r"[А-ЯA-Z]{1,4}\d+(?:[.-]\d+)*", r["text"])
            }
            if codes:
                # Отдельная колонка исключает сдвиг ответов на соседние описания сетей.
                targets = codes
                rows = list(codes.values())
            crops = await sheet.crops([cover(rows)])
            if not crops:
                logger.warning("legend_unavailable page=%s reason=source", page)
                continue
            crop = crops[0]
            columns = sorted({r["column_id"] for r in rows})
            lines = sorted({int(r["row_id"].rsplit("-r", 1)[1]) for r in rows})
            fields = []
            for key, r in targets.items():
                row = lines.index(int(r["row_id"].rsplit("-r", 1)[1])) + 1
                fields.append(
                    f"{key} строка {row}, колонка {1 + columns.index(r['column_id'])}"
                )
            try:
                result = await self.vision_model.generate_json(
                    prompt=f"Точное чтение {table_id}. Вырезка из оригинала, границы 0..1000 "
                    f"{crop.x_min:.3f} {crop.y_min:.3f} {crop.x_max:.3f} {crop.y_max:.3f}. "
                    + instruction("graphics.legend")
                    + "\nНе достраивай символы. Верни пустую строку, если неразборчиво. "
                    "Одному адресу соответствует одна строка в указанном порядке.\n"
                    + "\n".join(fields)
                    + reading_instruction(),
                    schema={
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(targets),
                        "properties": {
                            k: {"type": "string", "maxLength": 160} for k in targets
                        },
                    },
                    stage=f"legend_reading:{page}:{table_id.rsplit('-t', 1)[1]}",
                    num_predict=600,
                    seed=310,
                    image_bytes=crop.image_bytes,
                )
            except VisionModelError as exc:
                logger.warning(
                    "legend_unavailable page=%s reason=%s", page, type(exc).__name__
                )
                continue
            if result.metrics and result.metrics.done_reason == "length":
                logger.warning("legend_unavailable page=%s reason=length", page)
                continue
            for key, r in targets.items():
                val = str(result.payload.get(key, "")).strip()
                if re.fullmatch(r"[А-ЯA-Z]{1,4}\d+(?:[.-]\d+)*", r["text"]):
                    val = val.strip("─—–- ")
                    if not re.fullmatch(r"[А-ЯA-Z]{1,4}\d+(?:[.-]\d+)*", val):
                        continue
                elif not val or val.lower() not in r["original"].lower():
                    continue
                sheet.details[key] = val
            logger.info(
                "legend_reading page=%s requested=%s resolved=%s",
                page,
                len(targets),
                len(targets.keys() & sheet.details.keys()),
            )
