# services/api-gateway/src/pdrd_api_gateway/application/ports/analysis_pdf_export.py

"""Application contracts annotated PDF export."""

from dataclasses import dataclass
from typing import Protocol

from pdrd_api_gateway.application.ports.analysis_visualization import (
    AnalysisBoundingBox,
)


class AnalysisPdfExportError(RuntimeError):
    """Безопасная классификация ошибки внутреннего PDF-сервиса."""

    def __init__(self, *, code: str, status_code: int, request_id: str) -> None:
        """Сохраняет код и идентификатор без тела внутреннего HTTP-ответа."""
        super().__init__("Не удалось подготовить PDF. Код обращения: " + request_id)
        self.code = code
        self.status_code = status_code
        self.request_id = request_id


@dataclass(frozen=True, slots=True)
class AnalysisPdfAnnotation:
    """Одно finding annotation для Document Service."""

    number: int
    finding_id: str
    page_number: int
    title: str
    content: str
    regions: tuple[
        AnalysisBoundingBox,
        ...,
    ]
    callout_box: AnalysisBoundingBox | None = None
    origin: str = "vlm"
    align_specification: bool = False

    def as_dict(
        self,
    ) -> dict[
        str,
        object,
    ]:
        """Возвращает JSON-ready annotation."""
        result = {
            "number": self.number,
            "finding_id": self.finding_id,
            "page_number": self.page_number,
            "title": self.title,
            "content": self.content,
            "regions": [region.as_dict() for region in self.regions],
        }
        if self.callout_box is not None:
            result["callout_box"] = self.callout_box.as_dict()
        if self.align_specification:
            result["align_specification"] = True
        if self.origin != "vlm":
            result["origin"] = self.origin
        return result


@dataclass(frozen=True, slots=True)
class AnalysisPdfReportField:
    """Одно поле PDF report."""

    label: str
    value: str
    href: str | None = None

    def as_dict(
        self,
    ) -> dict[
        str,
        str,
    ]:
        """Возвращает JSON-ready field."""
        return {
            "label": self.label,
            "value": self.value,
            **({"href": self.href} if self.href else {}),
        }


@dataclass(frozen=True, slots=True)
class AnalysisPdfReportFinding:
    """Один finding appended report."""

    title: str
    fields: tuple[
        AnalysisPdfReportField,
        ...,
    ]
    origin: str = "vlm"

    def as_dict(
        self,
    ) -> dict[
        str,
        object,
    ]:
        """Возвращает JSON-ready finding."""
        result = {
            "title": self.title,
            "fields": [field.as_dict() for field in self.fields],
        }
        if self.origin != "vlm":
            result["origin"] = self.origin
        return result


@dataclass(frozen=True, slots=True)
class AnalysisPdfReport:
    """Полный appended PDF report."""

    title: str
    metadata: tuple[
        AnalysisPdfReportField,
        ...,
    ]
    summary: str
    findings: tuple[
        AnalysisPdfReportFinding,
        ...,
    ]
    limitations: tuple[
        str,
        ...,
    ]

    def as_dict(
        self,
    ) -> dict[
        str,
        object,
    ]:
        """Возвращает JSON-ready report."""
        return {
            "title": self.title,
            "metadata": [field.as_dict() for field in self.metadata],
            "summary": self.summary,
            "findings": [finding.as_dict() for finding in self.findings],
            "limitations": list(
                self.limitations,
            ),
        }


@dataclass(frozen=True, slots=True)
class AnalysisAnnotatedPdfDocument:
    """Готовый downloadable PDF."""

    content: bytes
    file_name: str


class AnalysisAnnotatedPdfRenderer(
    Protocol,
):
    """Контракт Document Service annotated PDF adapter."""

    async def render(
        self,
        *,
        pdf_content: bytes,
        file_name: str,
        annotations: tuple[
            AnalysisPdfAnnotation,
            ...,
        ],
        report: AnalysisPdfReport,
    ) -> bytes:
        """Строит annotated PDF."""
        ...
