# services/api-gateway/src/pdrd_api_gateway/application/ports/analysis_visualization.py

"""Application ports lazy-визуализации результата анализа."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class AnalysisBoundingBox:
    """Нормализованный bbox 0..1000 с сохранением дробных координат."""

    x_min: float
    y_min: float
    x_max: float
    y_max: float

    def __post_init__(
        self,
    ) -> None:
        """Проверяет bbox."""
        coordinates = (
            self.x_min,
            self.y_min,
            self.x_max,
            self.y_max,
        )

        if any(coordinate < 0 or coordinate > 1000 for coordinate in coordinates):
            raise ValueError(
                "BBox coordinates должны быть в диапазоне 0..1000.",
            )

        if self.x_min >= self.x_max or self.y_min >= self.y_max:
            raise ValueError(
                "BBox должен иметь положительную площадь.",
            )

    def as_dict(
        self,
    ) -> dict[
        str,
        float,
    ]:
        """Возвращает JSON-ready bbox."""
        return {
            "x_min": self.x_min,
            "y_min": self.y_min,
            "x_max": self.x_max,
            "y_max": self.y_max,
        }


@dataclass(frozen=True, slots=True)
class AnalysisTextWord:
    """PDF text word вместе с его реальным bbox."""

    text: str

    bbox: AnalysisBoundingBox

    block_no: int
    line_no: int
    word_no: int


@dataclass(frozen=True, slots=True)
class AnalysisVisualRegion:
    """Одна визуальная область finding."""

    bbox: AnalysisBoundingBox

    source: str

    confidence: float

    label: str | None = None

    def as_dict(
        self,
    ) -> dict[
        str,
        object,
    ]:
        """Возвращает JSON-ready region."""
        return {
            "bbox": self.bbox.as_dict(),
            "source": self.source,
            "confidence": self.confidence,
            "label": self.label,
        }


@dataclass(frozen=True, slots=True)
class AnalysisFindingTarget:
    """Finding, который требуется найти на странице."""

    finding_id: str
    comment: str
    evidence: str

    visual_regions: tuple[
        AnalysisVisualRegion,
        ...,
    ] = ()


@dataclass(frozen=True, slots=True)
class AnalysisFindingLocation:
    """Visual location одного finding."""

    finding_id: str

    status: str

    regions: tuple[
        AnalysisVisualRegion,
        ...,
    ]

    confidence: float

    method: str

    @property
    def bbox(
        self,
    ) -> AnalysisBoundingBox | None:
        """Возвращает primary bbox для backward compatibility."""
        if not self.regions:
            return None

        return self.regions[0].bbox

    @classmethod
    def located(
        cls,
        *,
        finding_id: str,
        regions: tuple[
            AnalysisVisualRegion,
            ...,
        ],
        confidence: float,
        method: str,
    ) -> "AnalysisFindingLocation":
        """Создаёт located location."""
        if not regions:
            return cls.unlocated(
                finding_id=finding_id,
            )

        return cls(
            finding_id=finding_id,
            status="located",
            regions=regions,
            confidence=min(
                max(
                    confidence,
                    0.0,
                ),
                1.0,
            ),
            method=method,
        )

    @classmethod
    def unlocated(
        cls,
        *,
        finding_id: str,
    ) -> "AnalysisFindingLocation":
        """Создаёт безопасный fallback."""
        return cls(
            finding_id=finding_id,
            status="unlocated",
            regions=(),
            confidence=0.0,
            method="unlocated",
        )

    def as_dict(
        self,
    ) -> dict[
        str,
        object,
    ]:
        """Возвращает JSON-ready location."""
        bbox = self.bbox

        return {
            "finding_id": self.finding_id,
            "status": self.status,
            "bbox": (bbox.as_dict() if bbox is not None else None),
            "regions": [region.as_dict() for region in self.regions],
            "confidence": self.confidence,
            "method": self.method,
        }


@dataclass(frozen=True, slots=True)
class AnalysisPagePreview:
    """Один rendered PDF-preview."""

    page_number: int

    width_points: float
    height_points: float

    image_base64: str

    extracted_text: str

    text_words: tuple[
        AnalysisTextWord,
        ...,
    ] = ()

    def as_dict(
        self,
    ) -> dict[
        str,
        object,
    ]:
        """Возвращает frontend payload без internal text geometry."""
        return {
            "page_number": self.page_number,
            "width_points": self.width_points,
            "height_points": self.height_points,
            "image_base64": self.image_base64,
        }


class AnalysisPdfPageRenderer(Protocol):
    """Контракт повторного рендера исходного PDF."""

    async def render(
        self,
        *,
        pdf_content: bytes,
        file_name: str,
        page_spec: str | None,
    ) -> tuple[
        AnalysisPagePreview,
        ...,
    ]:
        """Рендерит selected pages."""
        ...


class AnalysisFindingLocator(Protocol):
    """Контракт legacy VLM fallback visual localization."""

    async def localize(
        self,
        *,
        page_number: int,
        analysis_document_id: str | None = None,
        prompt_snapshot_ref: str | None = None,
        extracted_text: str,
        image_base64: str,
        findings: tuple[
            AnalysisFindingTarget,
            ...,
        ],
    ) -> tuple[
        AnalysisFindingLocation,
        ...,
    ]:
        """Локализует unresolved legacy findings одним запросом на страницу."""
        ...
