# services/api-gateway/src/pdrd_api_gateway/application/report_evidence.py

"""Компактная проекция сохранённых доказательств без перезаписи исходной редакции."""

import re
from collections import defaultdict

from pdrd_api_gateway.application.normative_display import (
    coverage_caption,
    normative_display,
)


def page_ranges(pages):
    """Сворачивает только последовательные физические страницы."""
    groups = []
    for page in sorted(set(pages)):
        if groups and groups[-1][1] + 1 == page:
            groups[-1][1] = page
        else:
            groups.append([page, page])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in groups)


def document_excerpt(text: str) -> str:
    """Выделяет только заголовки и шифр из таблицы состава тома старой редакции."""
    if len(text) < 300:
        return text
    parts = [
        re.search(pattern, text, re.I)
        for pattern in (
            r"обозначение\s+наименование",
            r"текстовая\s+часть",
            r"графическая\s+часть",
            r"(?<!\S)\S+-[СC](?!\S)",
        )
    ]
    if all(parts):
        return " … ".join(match[0] for match in parts)
    return text


def document_quotes(sources):
    """Группирует дословные цитаты, разделяя редакции, условия и документы."""
    groups = defaultdict(set)
    for source in sources:
        if not isinstance(source, dict):
            continue
        text = str(source.get("evidence_text") or source.get("text") or "").strip()
        page = source.get("page")
        if not text or not str(page).isdigit():
            continue
        key = tuple(
            str(source.get(k) or "")
            for k in ("document_id", "source_sha256", "revision", "scope")
        )
        groups[(key, text)].add(int(page))
    return "\n".join(
        f"PDF {page_ranges(pages)} · {text}" for (_, text), pages in groups.items()
    )


def _shared_subject(text, proof):
    """Отсекает посторонний листовой контекст без совпадающего обозначения или предмета."""

    def tokens(value):
        return {
            word[:6]
            for word in re.findall(
                r"\b(?:[а-яa-z]{5,}|[а-яa-z]+\d+(?:[.-]\d+)*)\b", value.casefold()
            )
            if word
            not in {
                "проверить",
                "уточнить",
                "системы",
                "система",
                "проекта",
                "странице",
                "указано",
                "номер",
                "листе",
            }
        }

    return bool(tokens(text) & tokens(proof))


def reviewed_quotes(lines, *, focus=""):
    """Поддерживает старые строки Review с префиксом ID и страницы."""
    grouped = []
    original = []
    for line in lines:
        match = re.fullmatch(r"(D-[\w-]+),\s*стр\.\s*(\d+):\s*(.+)", line, re.S)
        if match:
            excerpt = document_excerpt(match[3])
            if not focus or _shared_subject(focus, excerpt):
                grouped.append({"page": match[2], "text": " ".join(excerpt.split())})
        elif line.strip():
            original.append(line)
    return "\n".join(filter(None, [document_quotes(grouped), *dict.fromkeys(original)]))


def conclusion_origin(finding):
    """Приписывает участие только этапам, явно записанным в происхождении."""
    origins = {
        row.get("origin")
        for row in finding.get("origin_assertions", [])
        if isinstance(row, dict)
    }
    result = []
    if origins & {"programmatic_engineering_check", "equipment_program_check"}:
        result.append("правило")
    if origins & {
        "finalization_model_output",
        "vlm",
        "vlm_candidate",
        "model_candidate",
    }:
        result.append("модель")
    return " + ".join(result)


def report_summary(result: dict, *, can_link: bool = True) -> dict:
    """Возвращает только адреса D и поля первого экрана, оставляя result.json неизменным."""
    findings = []
    number = 0
    for index, finding in enumerate(result.get("findings") or []):
        if not isinstance(finding, dict):
            findings.append(finding)
            continue
        row = dict(finding)
        if row.get("origin") != "manual":
            for key in ("comment", "recommendation", "evidence"):
                if isinstance(row.get(key), str):
                    row[key] = display_addresses(row[key])
        row["conclusion_origin"] = conclusion_origin(finding)
        row["normative_review"] = normative_display(finding, can_link=can_link)
        if (
            row.get("category") == "document_consistency"
            and row.get("status") == "confirmed"
            and not row["normative_review"]
        ):
            row["status_text"] = "Подтверждено по проекту"
        row.pop("origin_assertions", None)
        row["evidence_index"] = index
        if row.get("status") == "hypothesis":
            row["display_number"] = None
        else:
            number += 1
            row["display_number"] = number
        for key in ("evidence_locations", "document_context_basis_sources"):
            if key in row:
                row[key] = [
                    {
                        k: v
                        for k, v in entry.items()
                        if k
                        in {
                            "page",
                            "fact_id",
                            "source_id",
                            "document_id",
                            "revision",
                            "source_sha256",
                        }
                    }
                    for entry in row[key] or ()
                    if isinstance(entry, dict)
                ]
        if row.get("document_context_basis_sources") or row.get("evidence_locations"):
            row.pop("evidence", None)
        findings.append(row)
    # Полные страницы с OCR, результатами поиска и копиями замечаний выдаются
    # только в исходном результате. Навигация использует отдельную карту областей.
    compact = {**result, "findings": findings}
    compact["normative_summary"] = coverage_caption(
        result,
        [
            row.get("normative_review")
            for row in findings
            if isinstance(row, dict) and row.get("status") != "hypothesis"
        ],
    )
    compact.pop("pages", None)
    compact["limitations"] = list(
        display_limitations(result.get("limitations"), result.get("pages"))
    )
    return compact


def _shared_addresses(sources, locations):
    """Связывает две проекции одного факта только при однозначных реквизитах."""
    addresses = {}
    for item in [*sources, *locations]:
        if not isinstance(item, dict) or not item.get("source_id"):
            continue
        key = (item["source_id"], item.get("page"))
        record = addresses.setdefault(key, {})
        if record is None:
            continue
        for field in (
            "document_id",
            "revision",
            "source_sha256",
            "scope",
            "fact_id",
            "row_id",
        ):
            value = item.get(field)
            if value is None or value == "":
                continue
            if field in record and record[field] != value:
                addresses[key] = None
                break
            record[field] = value
    return addresses


def evidence_details(finding: dict) -> dict:
    """Раскрывает цитаты по исходным адресам, исключая старую сводную строку в указателях."""
    sources = finding.get("document_context_basis_sources") or []
    locations = finding.get("evidence_locations") or []
    volume = any(
        (entry.get("check") or {}).get("property_key") == "document_part_role"
        for entry in finding.get("origin_assertions", [])
        if isinstance(entry, dict)
    )
    rows = []
    addresses = _shared_addresses(sources, locations)
    cited = set()
    for i, item in enumerate([*sources, *locations]):
        if not isinstance(item, dict):
            continue
        # До v11 агрегат сохранялся в указателях без fact_id с ID самого замечания.
        pointer = (
            sources
            and not item.get("fact_id")
            and str(item.get("source_id", "")).startswith("program-")
        )
        text = "" if pointer else (item.get("evidence_text") or item.get("text") or "")
        key = (item.get("source_id"), item.get("page"), text)
        address = addresses.get(key[:2])
        if i < len(sources) and address is not None:
            cited.add(key)
        elif key in cited:
            # Геометрия остаётся доступной по собственному адресу без второй цитаты.
            text = ""
        if volume:
            text = document_excerpt(text)
        rows.append(
            {
                **{
                    k: v
                    for k, v in item.items()
                    if k
                    in {
                        "page",
                        "source_id",
                        "fact_id",
                        "document_id",
                        "revision",
                        "source_sha256",
                        "scope",
                        "visual_regions",
                        "row_id",
                    }
                },
                **(address or {}),
                "text": text,
            }
        )
    return {
        "finding_id": finding.get("finding_id"),
        "locations": rows,
        "evidence": "" if sources else finding.get("evidence", ""),
    }


_TECH = re.compile(
    r"(?i)\b(?:PAGE\s+TEXT|PDF_TEXT|D-p\d+-[\w-]+|assertion-[\w-]+|[DTNU]-sources?|T-first|pipeline|source_id|fact_id|generation_id|evidence_locations)\b"
)
_ACTION = re.compile(
    r"\b(?:уточнить|проверить|исправить|привести|согласовать|увязать|указать|обосновать|сопоставить|дополнить|приведите|проверьте|уточните)\b",
    re.I,
)


def display_addresses(text: str) -> str:
    """Показывает физическую страницу вместо внутреннего адреса чтения, не меняет источник."""
    text = re.sub(
        r"\bD-p0*([1-9]\d*)-(?:f\d+(?:/f\d+)*|c\d+|adj)\b",
        lambda m: "стр. " + m[1],
        text,
    )
    text = re.sub(r"\s*\(p\d+r\d+(?:,\s*p\d+r\d+)*\)", "", text)
    text = re.sub(r"\bp([1-9]\d*)r\d+\b", r"стр. \1", text)
    text = re.sub(r"\b(стр\.\s*(\d+))\s*[-–—]\s*стр\.\s*\2\b", r"\1", text)
    text = re.sub(r"\bunfinished(?=\s+предложени)", "незавершённом", text)
    text = re.sub(r"\bДля подпитка\b", "Для подпитки", text)
    if text.endswith(("(", "«")):
        number = re.search(
            r"(?i)примечание\s*\((\d+)\)\s+(?:отсутствует|не приведено)", text
        )
        if number:
            return f"Проверить ссылку на примечание ({number[1]}). В перечне не найден соответствующий номер."
        complete = re.split(r"(?<=[.!?])\s+(?=[А-ЯЁ])", text)
        if len(complete) > 1:
            text = " ".join(complete[:-1])
    text = re.sub(r"(?<=[а-яёА-ЯЁ])::(?=\s)", ":", text)
    return re.sub(r"(?i)\bна листе:\s*на листе\b", "На листе", text)


def engineer_text(text):
    """Сворачивает перечисление физических страниц без потери оговорок и значений."""
    value = " ".join(str(text or "").split())
    value = display_addresses(value)
    return re.sub(
        r"\bстр\.\s*((?:\d+,\s*){2,}\d+)",
        lambda m: "стр. " + page_ranges(int(v) for v in m[1].split(",")),
        value,
    )


def compact_proof(text):
    """Пропускает только целые локальные цитаты. Длинные источники читаются по адресу."""
    value = engineer_text(text)
    if (
        not value
        or len(value) > 180
        or _TECH.search(value)
        or value.count(";") > 3
        or re.search(r"\bp\d+r\d+\b", value)
    ):
        return ""
    if value.count("«") != value.count("»") or value.count("(") != value.count(")"):
        return ""
    if (
        value.endswith((",", ":", ";", "…", "...", "—"))
        or len(re.findall(r"(?<!\w)\d+[.,]\d+", value)) > 6
    ):
        return ""
    if len(str(text)) in {160, 180, 360} and not re.search(r"[.!?]$", value):
        return ""
    # В исторических ответах встречается оборванный хвост даже ниже лимита поля.
    # Пару законченных записей оставляем целиком. Исходная цитата хранится в результате.
    if not value.endswith((".", "!", "?")):
        complete = re.split(r"(?<=[.!?])\s+(?=[А-ЯЁA-Z])", value)
        if len(complete) >= 3 and all(
            re.match(r"позиц(?:ия|ии)\s+\d+\s*:", s, re.I) for s in complete[:2]
        ):
            return " ".join(complete[:-1])
    return value


def card_support(text, action="", proofs=()):
    """Общая проекция первого уровня для автоматического PDF и утверждённой редакции."""
    result = []
    value = engineer_text(action)
    if (
        value
        and not _ACTION.search(text)
        and value.casefold() not in text.casefold()
        and not _TECH.search(value)
        and not re.search(
            r"указанн\w+ несоответствие|сопоставить исходные записи", value, re.I
        )
    ):
        result.append(("Действие", value))
    occupied = " ".join([text, *(value for _, value in result)]).casefold()
    shown = 0
    for proof in proofs:
        value = compact_proof(proof)
        if (
            not value
            or value.casefold() in occupied
            or len(occupied) + len(value) > 580
        ):
            continue
        if (
            len(
                set(re.findall(r"\w{4,}", value.lower()))
                - set(re.findall(r"\w{4,}", occupied))
            )
            < 2
        ):
            continue
        result.append(("На листе", re.sub(r"^На листе\s*:?\s*", "", value)))
        occupied += " " + value.casefold()
        shown += 1
        if shown == 2:
            break
    return result


def display_limitations(values, pages=None):
    """Не публикует технические сообщения обработки и справки о внутренних источниках."""
    result = []
    for source in values if isinstance(values, list) else []:
        text = compact_proof(source)
        if (
            text
            and re.search(
                r"не удалось|неразборчив|не прочитан|низк\w+ разрешен|не проверен|недоступ",
                text,
                re.I,
            )
            and not re.search(r"(?i)JSON|VLM|HTTP|traceback|https?://", text)
        ):
            result.append(text)
    raster_pages = []
    for row in pages if isinstance(pages, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("page_number"), int):
            continue
        data = row.get("understanding")
        for key in ("metrics", "understanding", "limited_reason"):
            data = data.get(key) if isinstance(data, dict) else None
        if data == "raster_without_addressed_text":
            raster_pages.append(row["page_number"])
    if raster_pages:
        result.append(
            f"Стр. {page_ranges(raster_pages)}. Для растра нет привязанного текстового слоя. "
            "Полнота чтения мелких обозначений не проверена. Сверьте их с оригиналом."
        )
    return tuple(dict.fromkeys(result))
