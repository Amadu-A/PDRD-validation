# services/api-gateway/src/pdrd_api_gateway/application/normative_pdf_sources.py

"""Адресные ссылки на разрешённый маршрут PDRD и исход проверки отдельного замечания."""

from urllib.parse import urlsplit

from pdrd_api_gateway.application.normative_display import normative_display
from pdrd_api_gateway.application.ports.analysis_pdf_export import (
    AnalysisPdfReportField,
)
from pdrd_api_gateway.application.report_evidence import compact_proof


def normative_pdf_fields(sources, *, public_origin: str = "", display=None, basis=""):
    """Не использует заголовок Host и произвольные URL. Доступ к файлу проверяется при открытии."""
    display = display or normative_display({"basis_sources": sources})
    fields = []
    fallback = compact_proof(basis)
    if not display:
        return (
            (AnalysisPdfReportField("Нормативное основание", fallback),)
            if fallback
            else ()
        )
    origin = urlsplit(public_origin)
    valid_origin = (
        origin.scheme in {"http", "https"}
        and bool(origin.hostname)
        and not origin.username
        and not origin.password
        and not origin.path.strip("/")
        and not origin.query
        and not origin.fragment
    )
    for ref in display["references"]:
        document, page = ref["document_id"], ref["page"]
        href = None
        if valid_origin and document and page:
            href = f"{public_origin.rstrip('/')}/api/v1/normative/documents/{document}/content#page={page}"
        value = ref["value"]
        if quote := compact_proof(ref["quote"]):
            value += ". " + quote
        fields.append(AnalysisPdfReportField(ref["label"], value, href=href))
    if not fields:
        fields.append(
            AnalysisPdfReportField(
                "Проверка по нормам",
                display["label"]
                + (". " + display["reason"] if display["reason"] else ""),
            )
        )
        if fallback and display["state"] == "unknown":
            fields.append(AnalysisPdfReportField("Запись об основании", fallback))
    return tuple(fields)
