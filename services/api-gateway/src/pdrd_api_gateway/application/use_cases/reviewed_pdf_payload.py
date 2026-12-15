# services/api-gateway/src/pdrd_api_gateway/application/use_cases/reviewed_pdf_payload.py

"""Чистое преобразование утверждённых замечаний в контракт Document Service."""

from pdrd_api_gateway.application.normative_display import (
    coverage_caption,
    normative_display,
)
from pdrd_api_gateway.application.normative_pdf_sources import normative_pdf_fields
from pdrd_api_gateway.application.ports.analysis_pdf_export import (
    AnalysisPdfAnnotation,
    AnalysisPdfReport,
    AnalysisPdfReportField,
    AnalysisPdfReportFinding,
)
from pdrd_api_gateway.application.ports.reviewed_pdf import ReviewedPdfManifest
from pdrd_api_gateway.application.report_evidence import (
    card_support,
    compact_proof,
    display_addresses,
    page_ranges,
    reviewed_quotes,
)


def reviewed_payload(
    manifest: ReviewedPdfManifest, *, public_origin: str = "", result=None
):
    """Сохраняет полный текст; не создаёт карточку для замечания без проверенной области."""
    annotations, findings = [], []
    result = result or {}
    originals = {
        (f.get("finding_id"), f.get("page")): f
        for f in result.get("findings") or ()
        if isinstance(f, dict)
    }
    displays = []
    for number, row in enumerate(manifest.findings, 1):
        original = originals.get((row.finding_id, row.page_number), {})
        # Основание из исходного анализа принадлежит только исходному тезису.
        unchanged = (
            row.origin != "manual"
            and original
            and " ".join(row.text.split())
            in {
                " ".join(text.split())
                for text in (
                    original.get("comment") or "",
                    display_addresses(original.get("comment") or ""),
                )
            }
            and (original.get("basis") or "") == row.normative_basis
        )
        display = normative_display(original) if unchanged else None
        if not original and row.origin != "manual" and row.normative_basis_sources:
            display = normative_display({"basis_sources": row.normative_basis_sources})
        displays.append(display)
        pages = sorted(
            {row.page_number, *(location.page for location in row.evidence_locations)}
        )
        page_label = (
            "PDF " + page_ranges(pages)
            if len(pages) > 2
            else ("Страницы " if len(pages) > 1 else "Страница ")
            + ", ".join(map(str, pages))
        )
        text = row.text if row.origin == "manual" else display_addresses(row.text)
        fields = (
            AnalysisPdfReportField("Замечание", text),
            AnalysisPdfReportField(
                "Решение",
                "Добавлено инженером"
                if row.origin == "manual"
                else "Принято инженером",
            ),
            *(
                AnalysisPdfReportField(label, value)
                for label, value in card_support(
                    row.text,
                    proofs=reviewed_quotes(
                        row.document_context_basis_sources, focus=row.text
                    ).splitlines(),
                )
            ),
            *(
                AnalysisPdfReportField(
                    "Документация производителя [EQ]", compact_proof(line)
                )
                for line in row.equipment_documentation_basis_sources
            ),
            *normative_pdf_fields(
                (),
                public_origin=public_origin,
                display=display,
                basis=row.normative_basis,
            ),
        )
        fields = tuple(field for field in fields if field.value and field.value.strip())
        title = f"№{number} · {page_label}"
        findings.append(
            AnalysisPdfReportFinding(title=title, fields=fields, origin=row.origin)
        )
        if row.regions:
            content = "\n\n".join(f"{field.label}: {field.value}" for field in fields)
            annotations.append(
                AnalysisPdfAnnotation(
                    number=number,
                    finding_id=row.finding_id,
                    page_number=row.page_number,
                    title=text
                    if len(pages) == 1
                    else f"К замечанию №{number} в отчёте",
                    content=content if len(pages) == 1 else f"№{number}",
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
                    number=number,
                    finding_id=row.finding_id,
                    page_number=location.page,
                    title=f"К замечанию №{number} в отчёте",
                    content=f"№{number}",
                    regions=location.regions,
                    origin=row.origin,
                )
            )
    return tuple(annotations), AnalysisPdfReport(
        title="Итоговый отчёт инженера",
        metadata=(
            AnalysisPdfReportField("Документ", manifest.source_filename),
            AnalysisPdfReportField("Утверждённая редакция", str(manifest.revision)),
        ),
        summary=f"Принято замечаний: {len(findings)}. "
        + coverage_caption(result, displays),
        findings=tuple(findings),
        limitations=(
            "Замечания без подтверждённой области приведены только в текстовом списке.",
        ),
    )
