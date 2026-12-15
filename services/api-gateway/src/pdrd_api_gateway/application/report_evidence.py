# services/api-gateway/src/pdrd_api_gateway/application/report_evidence.py

"""Компактная проекция сохранённых доказательств без перезаписи исходной редакции."""

import re
from collections import defaultdict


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


def reviewed_quotes(lines):
    """Поддерживает старые строки Review с префиксом ID и страницы."""
    grouped = []
    original = []
    for line in lines:
        match = re.fullmatch(r"(D-[\w-]+),\s*стр\.\s*(\d+):\s*(.+)", line, re.S)
        if match:
            grouped.append({"page": match[2], "text": document_excerpt(match[3])})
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


def report_summary(result: dict) -> dict:
    """Возвращает только адреса D и поля первого экрана, оставляя result.json неизменным."""
    findings = []
    for index, finding in enumerate(result.get("findings") or []):
        if not isinstance(finding, dict):
            findings.append(finding)
            continue
        row = dict(finding)
        row["conclusion_origin"] = conclusion_origin(finding)
        row.pop("origin_assertions", None)
        row["evidence_index"] = index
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
    return {**result, "findings": findings}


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
