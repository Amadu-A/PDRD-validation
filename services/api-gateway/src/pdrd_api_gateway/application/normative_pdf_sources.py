# services/api-gateway/src/pdrd_api_gateway/application/normative_pdf_sources.py

"""Исходные нормативные ссылки PDF: точная цитата, редакция, пункт и физическая страница."""

from urllib.parse import urlsplit
from uuid import UUID

from pdrd_api_gateway.application.ports.analysis_pdf_export import (
    AnalysisPdfReportField,
)
from pdrd_api_gateway.application.report_evidence import compact_proof


def normative_pdf_fields(sources, *, public_origin: str = ""):
    """Не создаёт фиктивный URL, если доверенный публичный адрес не настроен."""
    fields = []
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
    for source in sources:
        if not isinstance(source, dict):
            continue
        atomic = source.get("atomic_requirement") or {}
        if not isinstance(atomic, dict):
            atomic = {}
        code = (
            atomic.get("document_code")
            or source.get("source_file")
            or "Нормативный документ"
        )
        clause = ".".join(
            value
            for key in ("clause", "subclause")
            if isinstance(value := atomic.get(key), str) and value
        )
        page = source.get("page")
        value = str(code)
        if atomic.get("edition"):
            value += f", редакция {atomic['edition']}"
        if clause:
            value += f", п. {clause}"
        if page:
            value += f", стр. {page}"
        status = atomic.get("normative_status")
        status = status if isinstance(status, dict) else {}
        ids = status.get("evidence_ids")
        proven = isinstance(ids, list) and any(isinstance(i, str) and i for i in ids)
        label = "Нормативное основание [N]"
        state = status.get("edition_status")
        if (
            not proven
            or state != "current"
            or status.get("requirement_binding") != "mandatory"
        ):
            label = "Возможное основание"
            if state == "withdrawn":
                value += ". Редакция отменена"
            elif state == "current" and proven:
                value += ". Обязательность не подтверждена"
            else:
                value += ". Актуальность редакции не подтверждена, требуется проверка"
        if (quote := compact_proof(source.get("text"))) and len(fields) < 2:
            value += ". " + quote
        href = None
        try:
            document = str(UUID(str(source.get("document_id"))))
            physical_page = int(page)
            if valid_origin and physical_page > 0:
                href = f"{public_origin.rstrip('/')}/api/v1/normative/documents/{document}/content#page={physical_page}"
        except (ValueError, TypeError):
            pass
        fields.append(AnalysisPdfReportField(label, value, href=href))
    return tuple(fields)
