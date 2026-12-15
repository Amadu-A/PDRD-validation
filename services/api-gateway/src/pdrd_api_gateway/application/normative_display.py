# services/api-gateway/src/pdrd_api_gateway/application/normative_display.py

"""Одинаковое представление нормативной проверки в двух PDF и компактном отчёте."""

from collections import Counter
from uuid import UUID

from pdrd_api_gateway.application.normative_coverage import normative_coverage

_LABELS = {
    "verified": "Нормативное основание [N]",
    "possible": "Возможное основание",
    "not_found": "Нормативное основание не установлено",
    "incomplete": "Нормативная проверка не завершена",
    "not_run": "Нормативная проверка не выполнялась",
    "unknown": "Нет данных о нормативной проверке",
}
_QUESTIONS = {
    "fire_storage_basis",
    "fire_flow_basis",
    "protected_object_basis",
    "required_head_basis",
    "pipe_selection_basis",
    "rain_flow_basis",
    "reference_edition",
}


def citation_address(source: dict) -> tuple[str, int | None]:
    """Допускает переход только по UUID и физической странице, без URL из результата модели."""
    try:
        document = str(UUID(str(source.get("document_id"))))
        page = int(str(source.get("page")))
        if page > 0:
            return document, page
    except (ValueError, TypeError):
        pass
    return "", None


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _citation(source, *, applicable, can_link):
    atom = source.get("atomic_requirement")
    atom = atom if isinstance(atom, dict) else {}
    code = _text(atom.get("document_code"))
    title = code or _text(source.get("source_file"))
    clause = ".".join(v for k in ("clause", "subclause") if (v := _text(atom.get(k))))
    edition = _text(atom.get("edition"))
    quote = _text(source.get("text"))
    if not title and not quote:
        return None
    status = atom.get("normative_status")
    status = status if isinstance(status, dict) else {}
    ids = status.get("evidence_ids")
    proven = isinstance(ids, list) and any(_text(i) for i in ids)
    page = source.get("page")
    parts = [title or "Нормативный документ"]
    if edition:
        parts.append(f"редакция {edition}")
    if clause:
        parts.append(f"п. {clause}")
    if page:
        parts.append(f"стр. {page}")
    document, physical = citation_address(source)
    if status.get("edition_status") == "withdrawn":
        return None
    if not proven or status.get("edition_status") != "current":
        reason = "Актуальность редакции не подтверждена"
        if not applicable and clause:
            condition = {
                "high_pressure": "только для высокого давления",
                "low_pressure": "только для низкого давления",
                "consumer": "проверить точку у потребителя",
            }.get(source.get("condition"), "применимость требует проверки")
            reason += ". " + condition.capitalize()
    elif status.get("requirement_binding") != "mandatory":
        reason = "Обязательность требования не подтверждена"
    elif not applicable or not (code and clause and edition and physical):
        reason = "Применимость к решению не подтверждена"
    else:
        reason = ""
    return {
        "label": _LABELS["possible" if reason else "verified"],
        "value": ", ".join(parts) + (". " + reason if reason else ""),
        "document_id": document if can_link else "",
        "page": physical,
        "quote": quote if len(quote) <= 180 else "",
        "verified": not reason,
    }


def _items(rows):
    return (
        [row for row in rows if isinstance(row, dict)]
        if isinstance(rows, (tuple, list))
        else []
    )


def normative_display(finding, *, can_link=True):
    """Учитывает отбор по конкретному замечанию. Готовность корпуса не заменяет историю поиска."""
    origins = _items(finding.get("origin_assertions"))
    review = next(
        (x for x in reversed(origins) if x.get("origin") == "normative_review"), {}
    )
    checks = [
        x["check"]
        for x in origins
        if x.get("origin") == "programmatic_engineering_check"
        and isinstance(x.get("check"), dict)
    ]
    applied = {
        sid
        for check in checks
        if check.get("rule") == "requirement_plan"
        and check.get("status") == "confirmed"
        and (check.get("calculation") or {}).get("currency") == "current_mandatory"
        and check.get("reason_code")
        in {
            "applicable_requirement_violated",
            "customer_requirement_conflicts_with_norm",
        }
        for sid in (check.get("source_ids") or [])
    }
    state = review.get("state")
    references = {}
    partial = {}
    if state not in {"not_found", "not_run", "incomplete", "failed"}:
        for key, rows in (
            ("selected", finding.get("basis_sources")),
            ("possible", review.get("sources")),
            ("legacy", finding.get("normative_sources") if not review else None),
        ):
            for source in _items(rows):
                if (
                    review.get("section_id")
                    and source.get("section_id")
                    and review["section_id"] != source["section_id"]
                ):
                    continue
                item = _citation(
                    source,
                    applicable=key == "selected" and source.get("source_id") in applied,
                    can_link=can_link,
                )
                if item:
                    if key == "legacy" and not source.get("atomic_requirement"):
                        item["label"] = "Нормативные источники"
                    # Текст без адреса не должен заслонять полную ссылку резервного поля.
                    bucket = references if citation_address(source)[0] else partial
                    bucket.setdefault(
                        (item["value"], item["document_id"], item["quote"]), item
                    )
            if references:
                break
    references = references or partial
    if references:
        state = (
            "verified"
            if any(x["verified"] for x in references.values())
            else "possible"
        )
    elif state in {"failed", "selected", "possible", "incomplete"}:
        state = "incomplete"
    elif state not in _LABELS:
        if not (
            finding.get("category") == "normative_control"
            or finding.get("basis")
            or finding.get("basis_sources")
            or finding.get("normative_sources")
            or finding.get("normative_query")
            or any(c.get("property_key") in _QUESTIONS for c in checks)
        ):
            return None
        state = "unknown"
    reason = {
        "incomplete": "Не удалось получить или проверить источник.",
        "not_run": "Нет выполненного запроса для этого замечания.",
    }.get(state, "")
    return {
        "state": state,
        "label": _LABELS[state],
        "reason": reason,
        "references": list(references.values()),
    }


def coverage_caption(result, displays):
    """Знаменатель включает только видимые карточки соответствующей редакции."""
    coverage = normative_coverage(result) or result
    counts = Counter(row["state"] for row in displays if row)
    corpus = {
        "complete": "корпус получен",
        "incomplete": "корпус получен не полностью",
    }.get(coverage.get("normative_coverage"), "нет данных об охвате")
    details = ", ".join(
        f"{title} — {counts[state]}"
        for state, title in (
            ("verified", "с основанием"),
            ("possible", "с возможным основанием"),
            ("not_found", "без подходящего пункта"),
            ("not_run", "без запуска"),
            ("incomplete", "не завершено"),
            ("unknown", "без истории"),
        )
        if counts[state]
    )
    return (
        f"Документ — {corpus}. Нормативная проверка относится к {sum(counts.values())} "
        f"из {len(displays)} замечаний" + (f" ({details})" if details else "") + "."
    )
