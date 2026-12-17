# services/analysis-service/src/pdrd_analysis_service/transport/http/schemas.py

"""HTTP-схемы сервиса анализа."""

from typing import Any
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    model_validator,
)

from pdrd_analysis_service.domain.analysis import (
    DocumentContextSource,
    EquipmentDocumentationSource,
    ExperienceSource,
    FindingDraft,
    FindingVisualRegion,
    NormativeSource,
    PageFacts,
    TechnicalAssignmentConflictCandidate,
    TechnicalAssignmentSource,
    UserPackageSource,
    saved_source_kinds,
)
from pdrd_analysis_service.domain.document_context import document_fact_from_mapping
from pdrd_analysis_service.domain.project_context import ProjectContextSource
from pdrd_analysis_service.domain.visualization import (
    FindingLocalizationTarget,
)
from pdrd_analysis_service.transport.http.normative_corpus_schemas import (
    NormativeCorpusScope,
)


class PageFactsPayload(BaseModel):
    """HTTP-представление фактов страницы."""

    model_config = ConfigDict(
        extra="forbid",
    )

    discipline: str
    page_type: str
    summary: str

    objects: list[str]
    connections: list[str]
    labels: list[str]

    normative_queries: list[str]
    document_facts: list[dict[str, Any]] = Field(default_factory=list)
    equipment_identities: list[dict[str, Any]] | None = None
    equipment_specification: dict[str, Any] | None = None
    visual_specification_rows: list[dict[str, Any]] = Field(default_factory=list)
    visual_specification_notes: list[dict[str, Any]] = Field(default_factory=list)
    graphical_targets: list[dict[str, Any]] = Field(default_factory=list)

    def to_domain(
        self,
    ) -> PageFacts:
        """Преобразует payload в Domain."""
        return PageFacts(
            discipline=self.discipline,
            page_type=self.page_type,
            summary=self.summary,
            objects=tuple(
                self.objects,
            ),
            connections=tuple(
                self.connections,
            ),
            labels=tuple(
                self.labels,
            ),
            normative_queries=tuple(
                self.normative_queries,
            ),
            equipment_identities=tuple(self.equipment_identities or ()),
            equipment_specification=self.equipment_specification,
            visual_specification_rows=tuple(self.visual_specification_rows),
            visual_specification_notes=tuple(self.visual_specification_notes),
            graphical_targets=tuple(self.graphical_targets),
            document_facts=tuple(
                fact
                for raw in self.document_facts
                if (fact := document_fact_from_mapping(raw)) is not None
            ),
        )


class NormativeSourcePayload(BaseModel):
    """HTTP-представление управляемого нормативного источника."""

    model_config = ConfigDict(
        extra="forbid",
    )

    source_id: str
    point_id: str = ""
    score: float

    document_id: str | None = None
    section_id: str | None = None
    category_id: str | None = None
    source_sha256: str | None = None
    atomic_requirement: dict[str, Any] | None = None

    source_file: str | None = None
    source_path: str | None = None

    page: int | str | None = None
    chunk_index: int | str | None = None

    text: str

    def to_domain(
        self,
    ) -> NormativeSource:
        """Преобразует source в Domain."""
        return NormativeSource(
            source_id=self.source_id,
            point_id=self.point_id,
            score=self.score,
            source_file=self.source_file,
            source_path=self.source_path,
            page=self.page,
            chunk_index=self.chunk_index,
            text=self.text,
            document_id=self.document_id,
            section_id=self.section_id,
            category_id=self.category_id,
            source_sha256=self.source_sha256,
            atomic_requirement=self.atomic_requirement,
        )


class TechnicalAssignmentSourcePayload(BaseModel):
    """HTTP-представление источника технического задания."""

    model_config = ConfigDict(
        extra="forbid",
    )

    source_id: str
    point_id: str = ""
    score: float

    technical_assignment_id: str | None = None
    analysis_document_id: str | None = None
    section_id: str | None = None

    source_sha256: str | None = None
    source_file: str | None = None

    page: int | str | None = None
    text: str

    normative_refs: list[str] = Field(
        default_factory=list,
    )

    def to_domain(
        self,
    ) -> TechnicalAssignmentSource:
        """Преобразует T-source в Domain."""
        return TechnicalAssignmentSource(
            source_id=self.source_id,
            point_id=self.point_id,
            score=self.score,
            technical_assignment_id=(self.technical_assignment_id),
            analysis_document_id=(self.analysis_document_id),
            section_id=self.section_id,
            source_sha256=self.source_sha256,
            source_file=self.source_file,
            page=self.page,
            text=self.text,
            normative_refs=tuple(
                self.normative_refs,
            ),
        )


class TechnicalAssignmentConflictCandidatePayload(
    BaseModel,
):
    """T/N candidate для semantic validation."""

    model_config = ConfigDict(
        extra="forbid",
    )

    technical_assignment_source_id: str

    normative_source_ids: list[str]

    reason: str

    def to_domain(
        self,
    ) -> TechnicalAssignmentConflictCandidate:
        """Преобразует candidate в Domain."""
        return TechnicalAssignmentConflictCandidate(
            technical_assignment_source_id=(self.technical_assignment_source_id),
            normative_source_ids=tuple(
                self.normative_source_ids,
            ),
            reason=self.reason,
        )


class UserPackageSourcePayload(BaseModel):
    """HTTP-представление источника пользовательского пакета."""

    model_config = ConfigDict(
        extra="forbid",
    )

    source_id: str
    point_id: str = ""
    score: float

    document_id: str | None = None
    section_id: str | None = None
    category_id: str | None = None
    source_sha256: str | None = None

    source_file: str | None = None
    source_path: str | None = None

    page: int | str | None = None
    chunk_index: int | str | None = None

    text: str

    def to_domain(
        self,
    ) -> UserPackageSource:
        """Преобразует package source в Domain."""
        return UserPackageSource(
            source_id=self.source_id,
            point_id=self.point_id,
            score=self.score,
            source_file=self.source_file,
            source_path=self.source_path,
            page=self.page,
            chunk_index=self.chunk_index,
            text=self.text,
            document_id=self.document_id,
            section_id=self.section_id,
            category_id=self.category_id,
            source_sha256=self.source_sha256,
        )


class ExperienceSourcePayload(BaseModel):
    """HTTP-представление источника Базы опыта."""

    model_config = ConfigDict(
        extra="forbid",
    )

    source_id: str
    point_id: str = ""
    score: float

    project_id: str | None = None
    issue_id: str | None = None
    issue_text: str | None = None

    status: str | None = None
    verified_fixed: bool = False

    before_page: int | str | None = None
    after_page: int | str | None = None

    before_context: str = ""
    after_context: str = ""
    example_id: str | None = None
    example_revision: int | None = None
    tag: str | None = None
    decision: str | None = None
    learning_use: str | None = None
    negative_target: str | None = None

    def to_domain(
        self,
    ) -> ExperienceSource:
        """Преобразует source в Domain."""
        return ExperienceSource(
            source_id=self.source_id,
            point_id=self.point_id,
            score=self.score,
            project_id=self.project_id,
            issue_id=self.issue_id,
            issue_text=self.issue_text,
            status=self.status,
            verified_fixed=self.verified_fixed,
            before_page=self.before_page,
            after_page=self.after_page,
            before_context=self.before_context,
            after_context=self.after_context,
            example_id=self.example_id,
            example_revision=self.example_revision,
            tag=self.tag,
            decision=self.decision,
            learning_use=self.learning_use,
            negative_target=self.negative_target,
        )


class FindingVisualRegionPayload(BaseModel):
    """HTTP-представление области доказательства замечания."""

    model_config = ConfigDict(
        extra="forbid",
    )

    x_min: int = Field(
        ge=0,
        le=1000,
    )

    y_min: int = Field(
        ge=0,
        le=1000,
    )

    x_max: int = Field(
        ge=0,
        le=1000,
    )

    y_max: int = Field(
        ge=0,
        le=1000,
    )

    confidence: float = Field(
        ge=0,
        le=1,
    )

    label: str = Field(
        default="",
        max_length=120,
    )

    def to_domain(
        self,
    ) -> FindingVisualRegion:
        """Преобразует visual region в Domain."""
        return FindingVisualRegion(
            x_min=self.x_min,
            y_min=self.y_min,
            x_max=self.x_max,
            y_max=self.y_max,
            confidence=self.confidence,
            label=self.label,
        )


class DocumentContextSourcePayload(BaseModel):
    """Типизированное доказательство со страницы проверяемого PDF."""

    model_config = ConfigDict(extra="forbid")
    source_id: str
    page: int = Field(ge=1)
    evidence_text: str = ""
    text: str = ""
    fact_id: str | None = None
    chunk_index: int | None = Field(default=None, ge=0)
    score: float = 0.0
    match_type: str = ""
    subject: str = ""
    property: str = ""
    scope: str = ""
    visual_regions: list[FindingVisualRegionPayload] = Field(
        default_factory=list, max_length=4
    )

    def to_domain(self) -> DocumentContextSource:
        """Сохраняет источник вместе с независимыми от индекса областями."""
        return DocumentContextSource(
            **self.model_dump(exclude={"visual_regions"}),
            visual_regions=tuple(region.to_domain() for region in self.visual_regions),
        )


class EquipmentDocumentationSourcePayload(BaseModel):
    """Доказательство EQ с неизменяемой версией документа производителя."""

    model_config = ConfigDict(extra="forbid")
    source_id: str
    manufacturer: str
    model: str
    variant: str = ""
    property_name: str
    value_raw: str
    unit_raw: str
    page: int = Field(ge=1)
    snippet: str
    document_revision: str = ""
    sha256: str
    source_url: str
    trust_status: str

    def to_domain(self) -> EquipmentDocumentationSource:
        """Преобразует проверенный EQ snapshot в доменную модель."""
        return EquipmentDocumentationSource(**self.model_dump())


class FindingProvenancePayload(BaseModel):
    """Серверное происхождение замечания; входной список типов игнорируется."""

    document_context_source_ids: list[str] = Field(default_factory=list)
    document_context_basis_sources: list[DocumentContextSourcePayload] = Field(
        default_factory=list, max_length=2400
    )
    equipment_documentation_source_ids: list[str] = Field(default_factory=list)
    equipment_documentation_basis_sources: list[EquipmentDocumentationSourcePayload] = (
        Field(default_factory=list, max_length=100)
    )
    equipment_details: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def ignore_supplied_source_kinds(cls, value):
        """Исключает подмену происхождения при возврате результата через workflow."""
        if isinstance(value, dict):
            value = {key: item for key, item in value.items() if key != "source_kinds"}
        return value

    @model_validator(mode="after")
    def align_document_ids(self):
        """Оставляет ID только источников, сохранённых в самом замечании."""
        self.document_context_source_ids = list(
            dict.fromkeys(
                source.source_id for source in self.document_context_basis_sources
            )
        )
        self.equipment_documentation_source_ids = list(
            dict.fromkeys(
                source.source_id
                for source in self.equipment_documentation_basis_sources
            )
        )
        return self

    @computed_field
    @property
    def source_kinds(self) -> list[str]:
        """Вычисляет бейджи по фактически сохранённым массивам."""
        return list(
            saved_source_kinds(
                document=self.document_context_basis_sources,
                equipment=self.equipment_documentation_basis_sources,
                normative=getattr(self, "basis_sources", ()),
                technical=getattr(self, "technical_assignment_basis_sources", ()),
                user=getattr(self, "user_package_basis_sources", ()),
                experience=getattr(self, "experience_sources", ()),
            )
        )


class FindingDraftPayload(FindingProvenancePayload):
    """Finding между requirement-check и experience stages."""

    model_config = ConfigDict(
        extra="forbid",
    )

    finding_id: str

    page: int
    page_type: str

    category: str
    severity: str
    status: str

    comment: str
    evidence: str
    recommendation_draft: str

    confidence: float

    normative_source_ids: list[str]
    basis: str
    basis_sources: list[NormativeSourcePayload,]

    experience_query: str
    normative_query: str = ""

    technical_assignment_source_ids: list[str,] = Field(
        default_factory=list,
    )

    technical_assignment_basis_sources: list[TechnicalAssignmentSourcePayload,] = Field(
        default_factory=list,
    )

    user_package_source_ids: list[str,] = Field(
        default_factory=list,
    )

    user_package_basis_sources: list[UserPackageSourcePayload,] = Field(
        default_factory=list,
    )

    visual_regions: list[FindingVisualRegionPayload,] = Field(
        default_factory=list,
    )

    origin_assertions: list[dict[str, Any]] = Field(default_factory=list)

    object_ref: str = ""
    evidence_locations: list[dict[str, Any]] = Field(default_factory=list)

    def to_domain(
        self,
    ) -> FindingDraft:
        """Преобразует finding в Domain."""
        return FindingDraft(
            finding_id=self.finding_id,
            page=self.page,
            page_type=self.page_type,
            category=self.category,  # type: ignore[arg-type]
            severity=self.severity,  # type: ignore[arg-type]
            status=self.status,  # type: ignore[arg-type]
            comment=self.comment,
            evidence=self.evidence,
            recommendation_draft=(self.recommendation_draft),
            confidence=self.confidence,
            normative_source_ids=tuple(
                self.normative_source_ids,
            ),
            basis=self.basis,
            basis_sources=tuple(source.to_domain() for source in self.basis_sources),
            experience_query=(self.experience_query),
            normative_query=self.normative_query,
            technical_assignment_source_ids=tuple(
                self.technical_assignment_source_ids,
            ),
            technical_assignment_basis_sources=tuple(
                source.to_domain() for source in self.technical_assignment_basis_sources
            ),
            user_package_source_ids=tuple(
                self.user_package_source_ids,
            ),
            user_package_basis_sources=tuple(
                source.to_domain() for source in self.user_package_basis_sources
            ),
            visual_regions=tuple(region.to_domain() for region in self.visual_regions),
            origin_assertions=tuple(self.origin_assertions),
            object_ref=self.object_ref,
            evidence_locations=tuple(self.evidence_locations),
            document_context_source_ids=tuple(
                source.source_id for source in self.document_context_basis_sources
            ),
            document_context_basis_sources=tuple(
                source.to_domain() for source in self.document_context_basis_sources
            ),
            equipment_documentation_source_ids=tuple(
                source.source_id
                for source in self.equipment_documentation_basis_sources
            ),
            equipment_documentation_basis_sources=tuple(
                source.to_domain()
                for source in self.equipment_documentation_basis_sources
            ),
            equipment_details=dict(self.equipment_details),
        )


class UnderstandPageRequest(BaseModel):
    """Запрос понимания одного листа."""

    model_config = ConfigDict(
        extra="forbid",
    )

    page_number: int = Field(
        ge=1,
    )

    heuristic_page_type: str
    use_document_context: bool = True
    use_equipment_web_search: bool = False
    extracted_text: str
    equipment_specification: dict[str, Any] | None = None

    image_base64: str = Field(
        min_length=1,
    )


class UnderstandPageResponse(BaseModel):
    """Ответ page understanding."""

    facts: PageFactsPayload

    metrics: dict[
        str,
        Any,
    ]


class NormativeQueriesRequest(BaseModel):
    """Запрос построения retrieval queries."""

    model_config = ConfigDict(
        extra="forbid",
    )

    page_facts: PageFactsPayload

    extracted_text: str
    section_id: str | None = Field(default=None, max_length=200)

    project_context_texts: list[str] = Field(
        default_factory=list,
    )


class NormativeQueriesResponse(BaseModel):
    """Список normative/user retrieval queries."""

    queries: list[str]
    protected_query_count: int | None = None


class ProjectContextCheckSourcePayload(BaseModel):
    """Фрагмент ПЗ с собственной физической страницей для нормативной проверки."""

    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1)
    page: int | None = Field(default=None, ge=1)
    chunk_index: int | None = None
    score: float = 0.0
    text: str

    def to_domain(self) -> ProjectContextSource:
        """Передаёт ПЗ отдельно от native-текста анализируемой страницы."""
        return ProjectContextSource(
            self.source_id, self.score, self.page, self.chunk_index, self.text
        )


class CheckNormsRequest(BaseModel):
    """Запрос проверки N/T/U требований."""

    model_config = ConfigDict(
        extra="forbid",
    )
    document_id: UUID | None = None
    normative_corpus: NormativeCorpusScope | None = None

    page_number: int = Field(
        ge=1,
    )

    extracted_text: str

    page_facts: PageFactsPayload

    normative_sources: list[NormativeSourcePayload,]

    technical_assignment_sources: list[TechnicalAssignmentSourcePayload,] = Field(
        default_factory=list,
    )

    conflict_candidates: list[TechnicalAssignmentConflictCandidatePayload,] = Field(
        default_factory=list,
    )

    user_package_sources: list[UserPackageSourcePayload,] = Field(
        default_factory=list,
    )

    document_context_sources: list[DocumentContextSourcePayload] = Field(
        default_factory=list
    )
    project_context_sources: list[ProjectContextCheckSourcePayload] = Field(
        default_factory=list
    )

    image_base64: str = Field(
        min_length=1,
    )

    normative_system_prompt: str | None = None


class CheckNormsResponse(BaseModel):
    """Ответ requirement check."""

    summary: str
    results_reference: dict | None = None

    findings: list[FindingDraftPayload,]

    metrics: dict[
        str,
        Any,
    ]


class FindingLocalizationTargetPayload(
    BaseModel,
):
    """Финальный finding для legacy visual localization."""

    model_config = ConfigDict(
        extra="forbid",
    )

    finding_id: str = Field(
        min_length=1,
    )

    comment: str

    evidence: str

    def to_domain(
        self,
    ) -> FindingLocalizationTarget:
        """Преобразует payload в domain target."""
        return FindingLocalizationTarget(
            finding_id=self.finding_id,
            comment=self.comment,
            evidence=self.evidence,
        )


class FindingLocalizationRequest(BaseModel):
    """Запрос legacy bbox-localization одного PDF-листа."""

    model_config = ConfigDict(
        extra="forbid",
    )

    page_number: int = Field(
        ge=1,
    )

    extracted_text: str

    image_base64: str = Field(
        min_length=1,
    )

    findings: list[FindingLocalizationTargetPayload,]


class FindingBoundingBoxPayload(BaseModel):
    """Нормализованный bbox 0..1000."""

    x_min: int = Field(
        ge=0,
        le=1000,
    )

    y_min: int = Field(
        ge=0,
        le=1000,
    )

    x_max: int = Field(
        ge=0,
        le=1000,
    )

    y_max: int = Field(
        ge=0,
        le=1000,
    )


class FindingLocationPayload(BaseModel):
    """HTTP-представление прежнего формата положения замечания."""

    finding_id: str

    status: str

    bbox: FindingBoundingBoxPayload | None

    confidence: float = Field(
        ge=0,
        le=1,
    )


class FindingLocalizationResponse(BaseModel):
    """Ответ legacy visual localization."""

    locations: list[FindingLocationPayload,]

    metrics: dict[
        str,
        Any,
    ]


class FinalizeRequest(BaseModel):
    """Запрос финализации findings."""

    model_config = ConfigDict(
        extra="forbid",
    )
    document_id: UUID | None = None
    normative_corpus: NormativeCorpusScope | None = None

    findings: list[FindingDraftPayload,]

    experience_by_finding: dict[
        str,
        list[ExperienceSourcePayload,],
    ]

    normative_candidates: list[NormativeSourcePayload,] = Field(
        default_factory=list,
    )

    normative_candidates_by_finding: dict[
        str,
        list[NormativeSourcePayload,],
    ] = Field(
        default_factory=dict,
    )


class FinalFindingPayload(FindingProvenancePayload):
    """Итоговое замечание."""

    finding_id: str

    page: int
    page_type: str

    category: str
    severity: str
    status: str

    comment: str
    evidence: str
    recommendation: str

    confidence: float

    basis: str

    basis_sources: list[NormativeSourcePayload,]

    experience_sources: list[ExperienceSourcePayload,]

    technical_assignment_basis_sources: list[TechnicalAssignmentSourcePayload,] = Field(
        default_factory=list,
    )

    user_package_basis_sources: list[UserPackageSourcePayload,] = Field(
        default_factory=list,
    )

    visual_regions: list[FindingVisualRegionPayload,] = Field(
        default_factory=list,
    )

    origin_assertions: list[dict[str, Any]] = Field(default_factory=list)

    object_ref: str = ""
    evidence_locations: list[dict[str, Any]] = Field(default_factory=list)


class FinalizeResponse(BaseModel):
    """Ответ финализации findings."""

    summary: str
    results_reference: dict | None = None

    findings: list[FinalFindingPayload,]

    metrics: dict[
        str,
        Any,
    ]


class LiveHealthResponse(BaseModel):
    """Ответ проверки доступности."""

    status: str
    service: str
    version: str


class ReadyHealthResponse(BaseModel):
    """Ответ проверки готовности."""

    status: str
    service: str
    version: str

    dependencies: dict[
        str,
        bool,
    ]
