# services/analysis-service/src/pdrd_analysis_service/application/finding_norms.py

"""Адресный поиск для проектных решений и раздельный учёт подсказки и доказательства."""

import re
from dataclasses import replace

from pdrd_analysis_service.domain.analysis import FindingDraft, NormativeSource

_QUERIES = {
    "fire_storage_basis": "Расчётный объём пожарных резервуаров и водоёмов",
    "fire_flow_basis": "Расчётный расход воды на наружное пожаротушение зданий",
    "pipe_selection_basis": "Расчёт диаметров трубопроводов и потерь напора",
    "rain_flow_basis": "Расчётный расход дождевых вод",
}


def question_for_check(check) -> str:
    """Передаёт вопрос в существующий план поиска независимо от категории карточки."""
    if check.status != "needs_review":
        return ""
    key = check.property_key
    fact = check.observations[0].fact
    if key == "reference_edition":
        return fact.identifier
    if key == "protected_object_basis":
        return "Пожаротушение " + fact.identifier
    if key == "required_head_basis":
        if re.search("пожар", fact.evidence_text, re.I):
            return "Свободный напор в сети противопожарного водопровода"
        return "Свободный напор воды в сети"
    if key == "fire_flow_basis" and not re.search("наружн", fact.evidence_text, re.I):
        return "Расход воды на пожаротушение"
    return _QUERIES.get(key, "")


def _related(check, source):
    """Проверяет предмет первого положения, не доверяя рангу фрагмента и иллюстрациям ниже."""
    key = check.get("property_key")
    text = " ".join(source.text.casefold().replace("ё", "е").split())[:420]
    obj = check.get("object_key", "").casefold()
    facts = check.get("observations") or []
    evidence = (
        (facts[0].get("fact", {}).get("evidence_text") or "").casefold()
        if facts
        else ""
    )
    if key == "fire_storage_basis":
        return bool(
            re.search(r"объем\w* (?:пожарн\w* )?резервуар", text)
            and "пожар" in text
            and re.search(r"продолжительност|определя|расчет", text)
        )
    if key == "fire_flow_basis":
        return bool(
            "наружн" in evidence
            and re.search(r"расход\w* воды на наружн\w* пожаротушение", text)
            and re.search(r"здани|объект|сооружени", text)
            and all(
                token not in text or token in evidence
                for token in ("отсек", "лесоматериал", "автомобил", "контейнер")
            )
            and not re.search(r"резервуар|водоем|гидрант|населенн\w* пункт", text)
        )
    if key == "required_head_basis":
        return (
            "свободн" in text
            and "напор" in text
            and ("пожар" in text) == ("пожар" in evidence)
            and ("пожар" in evidence or ("питьев" in text and "питьев" in evidence))
            and not any(
                other in text and current in evidence
                for current, other in (
                    ("низкого давления", "высокого давления"),
                    ("высокого давления", "низкого давления"),
                )
            )
        )
    if key == "protected_object_basis":
        return "пожаротушен" in text and (
            ("склад" in obj and "угля" in obj and re.search(r"склад\w* угля", text))
            or ("котельн" in obj and "котельн" in text)
        )
    if key == "pipe_selection_basis":
        return bool(
            re.search(r"диаметр\w* (?:труб|водовод)", text)
            and re.search(r"гидравлич|потер\w* напора", text)
        )
    if key == "rain_flow_basis":
        return "дождев" in text and "расход" in text
    return False


def _assess(source: NormativeSource, check: dict, scope: dict):
    row = source.atomic_requirement or {}
    if (
        source.section_id != scope["section_id"]
        or source.document_id not in scope["document_ids"]
    ):
        return "outside_scope"
    pinned = scope.get("generation_ids", {}).get(source.document_id)
    if pinned and pinned != row.get("generation_id"):
        return "different_generation"
    if not all(
        row.get(k)
        for k in (
            "document_code",
            "clause",
            "edition",
            "requirement_id",
            "source_sha256",
            "point_id",
            "page",
        )
    ):
        return "missing_clause"
    if any(
        row.get(k) != getattr(source, k)
        for k in ("document_id", "point_id", "source_sha256", "page")
    ) or not row["document_code"].endswith(row["edition"]):
        return "inconsistent_source"
    status = row.get("normative_status")
    if isinstance(status, dict) and status.get("edition_status") == "withdrawn":
        return "withdrawn"
    if not _related(check, source):
        return "subject_not_established"
    return "possible"


def _condition(source):
    """Не подменяет выбор режима напора одновременной применимостью всех найденных правил."""
    text = " ".join(source.text.lower().split())[:200]
    if "свободный напор" in text:
        if "низкого давления" in text:
            return "low_pressure"
        if "высокого давления" in text:
            return "high_pressure"
        if "у потребителей" in text:
            return "consumer"
    return ""


def record_review(
    final, draft: FindingDraft, groups: dict, scope: dict | None, *, incomplete=False
):
    """Сохраняет исход поиска по ID. Пустая группа имеет смысл только при известном запросе."""
    check = next(
        (
            o.get("check") or {}
            for o in draft.origin_assertions
            if o.get("origin") == "programmatic_engineering_check"
        ),
        {},
    )
    explicit = bool(draft.normative_query)
    required = (
        explicit
        or draft.category == "normative_control"
        or bool(draft.normative_source_ids or final.basis_sources)
    )
    if not required:
        return final
    candidates = groups.get(draft.finding_id, ())
    transitions = []
    suggestions = {}
    state = "not_run"
    if final.basis_sources:
        state = "selected"
    elif incomplete:
        state = "incomplete"
    elif (
        scope
        and scope["document_ids"]
        and draft.finding_id in groups
        and (explicit or candidates or draft.category == "normative_control")
    ):
        state = "not_found"
        for source in candidates:
            reason = _assess(source, check, scope)
            atom = source.atomic_requirement or {}
            transitions.append(
                {
                    "source_id": source.source_id,
                    "requirement_id": atom.get("requirement_id"),
                    "reason": reason,
                }
            )
            if reason == "possible":
                key = (
                    source.document_id,
                    atom["clause"],
                    atom.get("subclause"),
                    source.page,
                )
                suggestions.setdefault(
                    key,
                    {
                        "source_id": source.source_id,
                        "document_id": source.document_id,
                        "section_id": source.section_id,
                        "source_sha256": source.source_sha256,
                        "page": source.page,
                        "atomic_requirement": atom,
                        "condition": _condition(source),
                    },
                )
        if suggestions:
            state = "possible"
    return replace(
        final,
        origin_assertions=(
            *final.origin_assertions,
            {
                "origin": "normative_review",
                "state": state,
                "query": draft.normative_query,
                "candidate_count": len(candidates),
                "section_id": scope.get("section_id") if scope else None,
                "transitions": transitions,
                "sources": list(suggestions.values()),
            },
        ),
    )
