# services/analysis-service/src/pdrd_analysis_service/application/equipment_pipeline.py

"""Подготовка EQ-кандидатов с сохранением источника для общего Finalization."""

from collections import defaultdict
from dataclasses import asdict, replace
from typing import Any

from pdrd_analysis_service.application.candidate_trace import trace_candidate
from pdrd_analysis_service.application.engineering_program import (
    equipment_proof_comment,
)
from pdrd_analysis_service.application.equipment_report import (
    model_report,
    position_report,
    report_statistics,
)
from pdrd_analysis_service.domain.equipment import (
    Comparison,
    EquipmentFact,
    InventoryItem,
    build_inventory,
    compare_equipment,
    equipment_key,
    equipment_property_checks,
    equipment_value_key,
    inventory_payload,
)
from pdrd_analysis_service.domain.equipment_specification import specification_report

_PROPERTY_LABELS = {
    "input_voltage": "входное напряжение",
    "output_voltage": "выходное напряжение",
    "rated_voltage": "номинальное напряжение",
    "input_current": "входной ток",
    "output_current": "выходной ток",
    "rated_current": "номинальный ток",
    "power": "мощность",
    "frequency": "частота",
    "ambient_temperature": "температура окружающей среды",
    "operating_mode": "режим работы",
    "contact_configuration": "конфигурация контактов",
    "trip_curve": "характеристика расцепления",
    "protection_degree": "степень защиты",
    "requires_earthing": "необходимость заземления",
}


def equipment_search_inputs(pages: list[dict]) -> list[dict]:
    """Готовит для EQ только признаки изделия без цитат, шифров и координат проекта."""
    result = []
    for item in build_inventory(pages):
        if not item.model or any(
            len(value) > 200
            for value in (item.model, item.manufacturer, item.variant, item.article)
        ):
            continue
        properties = dict.fromkeys(
            name
            for occurrence in item.occurrences
            if occurrence.link_status == "confirmed"
            for parameter in occurrence.parameters
            if 0 < len(name := str(parameter.get("property_name") or "").strip()) <= 80
        )
        result.append(
            {
                "manufacturer": item.manufacturer,
                "model": item.model,
                "variant": item.variant,
                "article": item.article,
                "variant_kind": item.variant_kind,
                "item_type": item.item_type,
                "name": item.search_name[:200],
                "reference": item.search_reference[:100],
                "manufacturer_status": item.manufacturer_status,
                "model_status": item.model_status,
                "status": item.status,
                "confidence": item.confidence,
                "properties": list(properties)[:8],
            }
        )
    return result


def _finding_query(item: InventoryItem, comparison: Comparison, page_type: str) -> str:
    """Готовит предметный запрос к опыту, сохраняя неоднозначность EQ сравнения."""
    property_label = _PROPERTY_LABELS.get(
        comparison.property_name, comparison.property_name
    )
    equipment_type = next(
        (
            occurrence.equipment_type
            for occurrence in item.occurrences
            if occurrence.page == comparison.page
            and occurrence.object_ref == comparison.object_ref
            and occurrence.equipment_type
        ),
        "не указан",
    )
    document_type = {"schematic": "схема", "drawing": "чертёж", "table": "таблица"}.get(
        page_type, page_type or "не указан"
    )
    project_value = f"{comparison.project_value} {comparison.project_unit}".strip()
    manufacturer_value = (
        f"{comparison.manufacturer_value} {comparison.manufacturer_unit}".strip()
    )
    variant_label = {"interface": "интерфейс", "model_name": "наименование модели"}.get(
        item.variant_kind, "исполнение"
    )
    return "\n".join(
        (
            "Выбор и применение оборудования в соответствии с техническими характеристиками производителя.",
            f"Тип проектного документа: {document_type}; тип оборудования: {equipment_type}.",
            f"Оборудование: {item.manufacturer} {item.model}; {variant_label}: {item.variant or 'не указано'}; "
            f"обозначение в проекте: {comparison.object_ref or 'не указано'}.",
            f"Проверяемая характеристика: {property_label} ({comparison.property_name}).",
            f"Значение в проекте: {project_value}; значение в документации производителя: {manufacturer_value}.",
            f"Факт на листе проекта: {comparison.project_evidence}",
            f"Результат сопоставления: {comparison.explanation}",
            "Применимость характеристики требует проверки инженером."
            if comparison.status == "needs_review"
            else "Обнаружено расхождение проектного значения с характеристикой производителя.",
            "Техническая документация производителя является EQ основанием; нормативное требование ищется отдельно.",
        )
    )


def compare_equipment_stage(
    pages: list[dict[str, Any]],
    search: dict[str, Any],
) -> dict[str, Any]:
    """Сопоставляет результаты поиска с физическими вхождениями проекта."""
    inventory = build_inventory(pages)
    by_key: dict[tuple[str, str, str], dict] = {}
    for raw in search.get("results", []):
        if not isinstance(raw, dict):
            continue
        identity = raw.get("identity")
        if not isinstance(identity, dict):
            continue
        key = equipment_key(
            *(
                str(identity.get(field) or "")
                for field in (
                    "manufacturer",
                    "model",
                    "variant",
                    "article",
                    "reference",
                )
            )
        )
        by_key[key] = raw

    page_types = {
        int(page.get("page_number", 0)): str(page.get("page_type") or "")
        for page in pages
    }
    candidates: dict[int, list[dict]] = defaultdict(list)
    comparisons: list[dict] = []
    warnings: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    models: list[dict] = []
    if search.get("warning"):
        warnings.append(str(search["warning"])[:300])

    for item in inventory:
        result = by_key.get(item.key) or {}
        row = model_report(item, result, [])
        models.append(row)
        site = result.get("manufacturer_site") or {}
        if (isinstance(site, dict) and site.get("relationship") == "analog") or (
            result.get("document") or {}
        ).get("applicability") == "analog":
            row.update(
                status="needs_identification",
                reason_code="manufacturer_unknown",
                reason="Аналог не подтверждает выбор проектного изделия; требуется идентификация производителя.",
            )
            warnings.append(row["reason"])
            continue
        verified_brand = result.get("resolved_manufacturer") or (
            result.get("document") or {}
        ).get("manufacturer")
        reference = item.item_type != "serial_equipment"
        if (
            reference
            and (result.get("document") or {}).get("applicability")
            == "technical_reference"
        ):
            item = replace(item, status="resolved")
        if item.status != "resolved" and not (
            not item.manufacturer
            and item.manufacturer_status == "unknown"
            and item.model_status == "confirmed"
            and item.confidence >= 0.75
            and verified_brand
            and result.get("status") in {"found", "local"}
        ):
            warnings.append(
                f"Оборудование {item.manufacturer} {item.model}: требуется уточнение."
            )
            continue
        if not item.manufacturer and verified_brand:
            item = replace(item, manufacturer=verified_brand, status="resolved")
        if not result:
            warnings.append(
                f"Документация для {item.manufacturer} {item.model} недоступна."
            )
            continue
        if result.get("warning"):
            warnings.append(str(result["warning"])[:300])
        if result.get("facts_status") == "partial_index":
            warnings.append(
                f"Индексация {item.manufacturer} {item.model} недоступна; использованы текстовые факты."
            )
        document = result.get("document")
        if not isinstance(document, dict) or not document.get("source_id"):
            warnings.append(
                f"Документация для {item.manufacturer} {item.model} не подтверждена."
            )
            continue
        article_conflict = (
            bool(item.article)
            and equipment_key("", "", "", item.article)[2]
            != equipment_key("", "", "", str(document.get("article") or ""))[2]
        )
        if (
            article_conflict
            or any(
                document.get(field)
                and equipment_key(
                    str(document.get("manufacturer") or item.manufacturer),
                    str(document.get("model") or item.model),
                    str(document.get("variant") or ""),
                )[index]
                != equipment_key(item.manufacturer, item.model, item.variant)[index]
                for index, field in enumerate(("manufacturer", "model", "variant"))
            )
            or (
                item.search_reference
                and equipment_key(
                    "", "", "", reference=str(document.get("reference") or "")
                )[2]
                != equipment_key("", "", "", reference=item.search_reference)[2]
            )
        ):
            reason_code = "article_mismatch" if article_conflict else "model_mismatch"
            row.update(
                status="needs_identification",
                reason_code=reason_code,
                reason="Не подтверждено исполнение или артикул изделия.",
                facts=[],
                document=None,
            )
            for part in row["occurrences"]:
                part.update(status="not_checked", reason_code=reason_code)
            diagnostics.append(
                {
                    "manufacturer": item.manufacturer,
                    "model": item.model,
                    "variant": item.variant,
                    "status": "not_comparable",
                    "reason": "Паспорт относится к другой модели или исполнению.",
                }
            )
            warnings.append(
                f"Для {item.manufacturer} {item.model} не подтверждена точная модификация документа."
            )
            continue
        trusted_document = (
            document.get("trust_status") == "trusted"
            and len(str(document.get("sha256") or "")) == 64
            and str(document.get("final_url") or "").startswith(("https://", "http://"))
        )
        if not trusted_document:
            warnings.append(
                f"Источник {item.manufacturer} {item.model} требует проверки достоверности."
            )
        allowed_document = document.get("trust_status") == "trusted" or (
            search.get("allow_unverified") is True
            and document.get("trust_status") == "unverified_user_override"
            and len(str(document.get("sha256") or "")) == 64
            and str(document.get("final_url") or "").startswith(("https://", "http://"))
        )
        if not allowed_document:
            row.update(
                status="incomplete",
                reason_code="source_unverified",
                reason="Источник не разрешён для этого задания; характеристики не использованы.",
            )
            continue
        complete_provenance = len(str(document.get("sha256") or "")) == 64 and str(
            document.get("final_url") or ""
        ).startswith(("https://", "http://"))
        if document.get("revision_ambiguous"):
            warnings.append(
                f"Для {item.manufacturer} {item.model} сохранено несколько ревизий: "
                "сравнение требует проверки применимости."
            )
        raw_facts = result.get("facts", [])
        facts = [
            EquipmentFact(
                property_name=str(fact.get("property_name") or ""),
                value_raw=str(fact.get("value_raw") or ""),
                unit_raw=str(fact.get("unit_raw") or ""),
                role=str(fact.get("role") or ""),
                current_type=str(fact.get("current_type") or ""),
                mode=str(fact.get("mode") or ""),
                variant=str(fact.get("variant") or ""),
                source_id=str(fact.get("document_source_id") or ""),
                source_page=int(fact.get("page") or 0),
                snippet=str(fact.get("snippet") or ""),
                confidence=(
                    0.0
                    if document.get("revision_ambiguous") or not complete_provenance
                    else float(fact.get("confidence") or 0)
                ),
                applicability=str(fact.get("applicability") or ""),
                phase=str(fact.get("phase") or ""),
                condition=str(fact.get("condition") or ""),
                configuration=str(fact.get("configuration") or ""),
                value_type=str(fact.get("value_type") or "number"),
                manufacturer=str(fact.get("manufacturer") or ""),
                model=str(fact.get("model") or ""),
                article=str(fact.get("article") or ""),
                document_revision=str(document.get("revision") or ""),
                table_title=str(fact.get("table_title") or ""),
                row_label=str(fact.get("row_label") or ""),
                column_label=str(fact.get("column_label") or ""),
            )
            for fact in raw_facts
            if isinstance(fact, dict)
            and fact.get("document_source_id") == document["source_id"]
            and int(fact.get("page") or 0) > 0
            and fact.get("snippet")
        ]
        if not facts:
            warnings.append(
                f"Для {item.manufacturer} {item.model} нужны подтверждённые EQ Facts."
            )
            continue
        if reference:
            # Нормативная/типовая характеристика не становится паспортом поставки.
            facts = [
                replace(
                    fact,
                    confidence=min(fact.confidence, 0.6),
                    applicability="technical_reference",
                )
                for fact in facts
            ]
        model_comparisons = compare_equipment(item, facts)
        row.update(
            model_report(item, result, [asdict(part) for part in model_comparisons])
        )
        row["property_checks"] = equipment_property_checks(
            item, facts, model_comparisons
        )
        if not model_comparisons and any(part.parameters for part in item.occurrences):
            diagnostics.append(
                {
                    "manufacturer": item.manufacturer,
                    "model": item.model,
                    "variant": item.variant,
                    "status": "not_comparable",
                    "reason": "Нет характеристик с совместимыми свойством, режимом и единицами.",
                }
            )
            warnings.append(
                f"{item.manufacturer} {item.model}: нет сравнимых характеристик."
            )
        for comparison in model_comparisons:
            comparisons.append(asdict(comparison))
            if comparison.applicability_status != "applicable":
                # Сохраняем исходные сравнения без размножения пользовательских претензий.
                key = (
                    item.key,
                    comparison.object_ref or comparison.page,
                    comparison.property_name,
                    comparison.source_id,
                    comparison.mode,
                    comparison.condition,
                    comparison.configuration,
                )
                diagnostic = next(
                    (part for part in diagnostics if part.get("identity") == key), None
                )
                if diagnostic is None:
                    diagnostic = {
                        "identity": key,
                        "status": "not_comparable",
                        "reason_code": comparison.reason_code,
                        "reason": comparison.explanation,
                        "comparisons": [],
                    }
                    diagnostics.append(diagnostic)
                diagnostic["comparisons"].append(asdict(comparison))
                continue
            if comparison.status not in {"mismatch_candidate", "needs_review"}:
                continue
            if not trusted_document:
                comparison = replace(
                    comparison,
                    status="needs_review",
                    explanation=(
                        "Сравнение выполнено по разрешённому в этом задании источнику; "
                        "достоверность документа требует проверки инженером."
                    ),
                )
            confirmed = comparison.status == "mismatch_candidate"
            basis = {
                "source_id": comparison.source_id,
                "manufacturer": item.manufacturer,
                "model": item.model,
                "variant": item.variant,
                "property_name": comparison.property_name,
                "value_raw": comparison.manufacturer_value,
                "unit_raw": comparison.manufacturer_unit,
                "page": comparison.source_page,
                "snippet": comparison.manufacturer_evidence,
                "document_revision": str(document.get("revision") or ""),
                "sha256": str(document.get("sha256") or ""),
                "source_url": str(document.get("final_url") or ""),
                "trust_status": str(document.get("trust_status") or ""),
            }
            candidates[comparison.page].append(
                {
                    "finding_id": comparison.candidate_id,
                    "page": comparison.page,
                    "page_type": page_types.get(comparison.page, ""),
                    "category": "equipment",
                    "severity": "warning",
                    "status": "confirmed" if confirmed else "needs_review",
                    "comment": equipment_proof_comment(item, comparison),
                    "evidence": comparison.project_evidence,
                    "recommendation_draft": (
                        "Проверить выбранное исполнение и привести проектное "
                        "значение в соответствие с документацией производителя."
                    ),
                    "confidence": 0.9 if confirmed else 0.65,
                    "normative_source_ids": [],
                    "basis": "Техническая документация производителя",
                    "basis_sources": [],
                    "experience_query": _finding_query(
                        item, comparison, page_types.get(comparison.page, "")
                    ),
                    "technical_assignment_source_ids": [],
                    "technical_assignment_basis_sources": [],
                    "user_package_source_ids": [],
                    "user_package_basis_sources": [],
                    "visual_regions": list(comparison.visual_regions),
                    "origin_assertions": [
                        {
                            "origin": "equipment_program_check",
                            "normative_property": _PROPERTY_LABELS.get(
                                comparison.property_name, comparison.property_name
                            ),
                            "occurrence_id": comparison.occurrence_id,
                            "product_id": item.product_id,
                            "item": asdict(item),
                            "facts": [asdict(fact) for fact in facts],
                            "candidate_id": comparison.candidate_id,
                        }
                    ],
                    "object_ref": comparison.object_ref,
                    "evidence_locations": [],
                    "document_context_source_ids": [],
                    "document_context_basis_sources": [],
                    "equipment_documentation_source_ids": [comparison.source_id],
                    "equipment_documentation_basis_sources": [basis],
                    "equipment_details": {
                        "manufacturer": item.manufacturer,
                        "model": item.model,
                        "variant": item.variant,
                        "article": item.article,
                        "variant_kind": item.variant_kind,
                        "object_ref": comparison.object_ref,
                        "property_name": comparison.property_name,
                        "project_value": comparison.project_value,
                        "project_unit": comparison.project_unit,
                        "manufacturer_value": comparison.manufacturer_value,
                        "manufacturer_unit": comparison.manufacturer_unit,
                        "comparison_status": comparison.status,
                        "project_code": comparison.project_code,
                        "under": comparison.under,
                        "mode": comparison.mode,
                        "condition": comparison.condition,
                        "configuration": comparison.configuration,
                        "applicability_status": comparison.applicability_status,
                    },
                }
            )

    # Сохраняем исходные сравнения без размножения пользовательских претензий.
    candidates = _consolidate_candidates(candidates)
    metrics = {
        key: sum(
            float(result.get("metrics", {}).get(key) or 0) for result in by_key.values()
        )
        for key in (
            "duration_ms",
            "vision_calls",
            "vision_cache_hits",
            "prompt_tokens",
            "output_tokens",
            "queries",
            "downloads",
            "verified_documents",
        )
    }
    for model in models:
        for part in model.get("occurrences", []):
            trace_candidate(
                "equipment_comparison",
                part["occurrence_id"],
                page=part["page"],
                product_id=model["product_id"],
                decision=part["status"],
                reason=part["reason_code"]
                if part["reason_code"]
                in {
                    "identity_uncertain",
                    "project_properties_missing",
                    "property_match",
                    "property_mismatch",
                    "article_mismatch",
                    "model_mismatch",
                    "facts_unavailable",
                    "source_unverified",
                    "document_not_found",
                    "revision_ambiguous",
                    "conditions_not_comparable",
                }
                else "see_equipment_report",
                link_status=part["link_status"],
            )
    return {
        "specification": specification_report(pages),
        "models": models,
        "statistics": report_statistics(models, inventory),
        "background": bool(search.get("background")),
        "revision": int(search.get("revision") or 0),
        "search_status": str(search.get("status") or "incomplete"),
        "policy": search.get("policy") or {},
        "metrics": metrics,
        "inventory": inventory_payload(inventory),
        "positions": position_report(models, specification_report(pages)),
        "comparisons": comparisons,
        "candidates_by_page": {str(page): rows for page, rows in candidates.items()},
        "warnings": warnings,
        "diagnostics": diagnostics,
        "status": (
            "incomplete"
            if warnings or search.get("status") != "completed"
            else "completed"
        ),
    }


def _consolidate_candidates(candidates: dict[int, list[dict]]) -> dict[int, list[dict]]:
    """Объединяет одинаковые EQ-претензии без потери страниц и оснований."""
    result: dict[int, list[dict]] = defaultdict(list)
    groups: dict[tuple, dict] = {}
    for rows in candidates.values():
        for row in rows:
            details = row["equipment_details"]
            key = tuple(
                str(details.get(name) or "").casefold()
                for name in (
                    "manufacturer",
                    "model",
                    "variant",
                    "article",
                    "object_ref",
                    "property_name",
                    "project_code",
                    "under",
                    "mode",
                    "condition",
                    "configuration",
                    "applicability_status",
                    "comparison_status",
                )
            )
            for value, unit in (
                ("project_value", "project_unit"),
                ("manufacturer_value", "manufacturer_unit"),
            ):
                key += (
                    equipment_value_key(
                        details[value], details[unit], details["property_name"]
                    )
                    or (details[value], details[unit]),
                )
            if not details.get("object_ref"):
                key += (row["page"],)
            key += (tuple(row["equipment_documentation_source_ids"]),)
            previous = groups.get(key)
            if previous is None:
                groups[key] = row
                result[row["page"]].append(row)
                continue
            for field in ("equipment_documentation_basis_sources", "origin_assertions"):
                previous[field].extend(
                    part for part in row[field] if part not in previous[field]
                )
            previous["evidence_locations"].append(
                {
                    "page": row["page"],
                    "source_id": row["finding_id"],
                    "text": row["evidence"],
                    "visual_regions": row["visual_regions"],
                }
            )
            previous["origin_assertions"].append(
                {
                    "origin": "merged_equipment_comparison",
                    "finding_id": row["finding_id"],
                    "page": row["page"],
                    "evidence": row["evidence"],
                    "visual_regions": row["visual_regions"],
                    "equipment_details": details,
                }
            )
            if row["page"] == previous["page"]:
                previous["visual_regions"].extend(
                    part
                    for part in row["visual_regions"]
                    if part not in previous["visual_regions"]
                )
    return result
