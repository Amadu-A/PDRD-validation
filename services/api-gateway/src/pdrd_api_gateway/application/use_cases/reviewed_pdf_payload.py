# services/api-gateway/src/pdrd_api_gateway/application/use_cases/reviewed_pdf_payload.py

"""Чистое преобразование утверждённых замечаний в контракт Document Service."""

from pdrd_api_gateway.application.normative_pdf_sources import normative_pdf_fields
from pdrd_api_gateway.application.ports.analysis_pdf_export import (
    AnalysisPdfAnnotation,
    AnalysisPdfReport,
    AnalysisPdfReportField,
    AnalysisPdfReportFinding,
)
from pdrd_api_gateway.application.ports.reviewed_pdf import ReviewedPdfManifest
from pdrd_api_gateway.application.report_evidence import page_ranges, reviewed_quotes


def reviewed_payload(manifest: ReviewedPdfManifest, *, public_origin: str = ""):
    """Сохраняет полный текст; не создаёт карточку для замечания без проверенной области."""
    annotations, findings = [], []
    for row in manifest.findings:
        pages = sorted(
            {row.page_number, *(location.page for location in row.evidence_locations)}
        )
        page_label = (
            "PDF " + page_ranges(pages)
            if len(pages) > 2
            else ("Страницы " if len(pages) > 1 else "Страница ")
            + ", ".join(map(str, pages))
        )
        fields = (
            AnalysisPdfReportField("Замечание", row.text),
            AnalysisPdfReportField("Нормативное основание", row.normative_basis),
            AnalysisPdfReportField(
                "Вывод", "инженер" if row.origin == "manual" else "проверено инженером"
            ),
            AnalysisPdfReportField(
                "Источники",
                " ".join(f"[{kind}]" for kind in row.source_kinds) or "Инженерное",
            ),
            AnalysisPdfReportField(
                "Контекст проверяемого PDF",
                reviewed_quotes(row.document_context_basis_sources),
            ),
            *(
                (
                    AnalysisPdfReportField(
                        "Документация производителя [EQ]",
                        "\n".join(row.equipment_documentation_basis_sources),
                    ),
                )
                if row.equipment_documentation_basis_sources
                else ()
            ),
            AnalysisPdfReportField("Тег", row.experience_tag),
            *normative_pdf_fields(
                row.normative_basis_sources, public_origin=public_origin
            ),
        )
        fields = tuple(field for field in fields if field.value and field.value.strip())
        title = f"№{row.number} · {page_label}"
        findings.append(
            AnalysisPdfReportFinding(title=title, fields=fields, origin=row.origin)
        )
        if row.regions:
            content = "\n\n".join(f"{field.label}: {field.value}" for field in fields)
            annotations.append(
                AnalysisPdfAnnotation(
                    number=row.number,
                    finding_id=row.finding_id,
                    page_number=row.page_number,
                    title=row.text
                    if len(pages) == 1
                    else f"К замечанию №{row.number} в отчёте",
                    content=content if len(pages) == 1 else f"№{row.number}",
                    regions=row.regions,
                    callout_box=row.callout_box,
                    origin=row.origin,
                )
            )
        for location in row.evidence_locations:
            if location.page == row.page_number or not location.regions:
                continue
            annotations.append(
                AnalysisPdfAnnotation(
                    number=row.number,
                    finding_id=row.finding_id,
                    page_number=location.page,
                    title=f"К замечанию №{row.number} в отчёте",
                    content=f"№{row.number}",
                    regions=location.regions,
                    origin=row.origin,
                )
            )
    return tuple(annotations), AnalysisPdfReport(
        title="Итоговый PDF после Human Review",
        metadata=(
            AnalysisPdfReportField("Документ", manifest.source_filename),
            AnalysisPdfReportField("Утверждённая редакция", str(manifest.revision)),
        ),
        summary=f"Принято замечаний: {len(findings)}.",
        findings=tuple(findings),
        limitations=(
            "Замечания без подтверждённой области приведены только в текстовом списке.",
        ),
    )
