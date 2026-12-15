# services/knowledge-service/src/pdrd_knowledge_service/application/use_cases/normative.py

"""Поиск нормативных требований."""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pdrd_knowledge_service.application.ports.embedding import (
    EmbeddingProvider,
    EmbeddingProviderError,
)
from pdrd_knowledge_service.application.ports.persistence import (
    NormativeCatalogUnitOfWorkFactory,
)
from pdrd_knowledge_service.application.ports.vector_store import (
    VectorStore,
)
from pdrd_knowledge_service.application.use_cases.normative_sections import (
    NormativeSectionNotFoundError,
)
from pdrd_knowledge_service.domain.normative_catalog import (
    CatalogArea,
    IndexingStatus,
)
from pdrd_knowledge_service.domain.normative_references import (
    clause_candidates,
    explicit_references,
    topic_words,
)
from pdrd_knowledge_service.domain.search import (
    NormativeSearchResult,
    NormativeSearchScope,
    NormativeSource,
    VectorPoint,
    VectorSearchCondition,
    VectorSearchFilter,
)

logger = logging.getLogger(
    __name__,
)

NORMATIVE_QUERY_INSTRUCTION = (
    "Given a description of a Russian engineering drawing or a technical "
    "check topic, retrieve the most directly applicable normative requirement "
    "for compliance verification."
)


class NormativeSearchScopeError(ValueError):
    """Некорректный набор нормативных документов для retrieval."""


class NormativeSearchScopeConflictError(RuntimeError):
    """Выбранный нормативный документ ещё не готов к retrieval."""


@dataclass(frozen=True, slots=True)
class SearchNormative:
    """Ищет нормативы для набора тем проверки."""

    embedding_provider: EmbeddingProvider
    vector_store: VectorStore

    collection: str
    embedding_model: str

    top_k: int
    max_sources: int

    min_score: float = 0.0

    unit_of_work_factory: NormativeCatalogUnitOfWorkFactory | None = None

    def __post_init__(
        self,
    ) -> None:
        """Проверяет bounded N retrieval threshold."""
        if not 0.0 <= self.min_score <= 1.0:
            raise ValueError(
                "min_score должен быть в диапазоне 0..1.",
            )

    async def execute(
        self,
        queries: list[str],
        *,
        section_id: UUID | None = None,
        document_ids: list[UUID] | None = None,
        expected_area: CatalogArea = CatalogArea.NORMATIVE,
        source_prefix: str = "N",
        query_instruction: str = NORMATIVE_QUERY_INSTRUCTION,
        allow_unscoped: bool = True,
        protected_query_count: int | None = None,
    ) -> NormativeSearchResult:
        """Выполняет embedding и managed scoped vector search."""
        scope = await self._resolve_scope(
            section_id=section_id,
            document_ids=document_ids,
            expected_area=expected_area,
            allow_unscoped=allow_unscoped,
        )

        normalized_queries = self._normalize_queries(
            queries,
        )

        if not normalized_queries:
            return NormativeSearchResult(
                queries=(),
                sources=(),
                embedding_model=self.embedding_model,
            )

        if not allow_unscoped and scope is None:
            return NormativeSearchResult(
                queries=normalized_queries,
                sources=(),
                embedding_model=self.embedding_model,
            )

        if scope is not None and not scope.document_ids:
            return NormativeSearchResult(
                queries=normalized_queries,
                sources=(),
                embedding_model=self.embedding_model,
            )

        vectors = await self.embedding_provider.embed(
            normalized_queries,
            instruction=query_instruction,
        )

        if len(vectors) != len(normalized_queries):
            raise EmbeddingProviderError(
                "Embedding provider вернул неверное количество "
                "vectors для нормативного поиска.",
            )

        search_filter = None

        if scope is not None:
            search_filter = self._build_scope_filter(
                scope,
            )

        elif (
            expected_area is CatalogArea.NORMATIVE
            and self.unit_of_work_factory is not None
        ):
            ready_document_ids = await self._list_ready_document_ids(
                area=CatalogArea.NORMATIVE,
            )

            if not ready_document_ids:
                return NormativeSearchResult(
                    queries=normalized_queries,
                    sources=(),
                    embedding_model=self.embedding_model,
                )

            search_filter = self._build_document_filter(
                ready_document_ids,
            )

        groups = await self._search_vectors(
            vectors=vectors,
            search_filter=search_filter,
        )

        raw_points_count = sum(
            len(
                points,
            )
            for points in groups
        )

        filtered_groups = self._filter_normative_points(
            groups,
            expected_area=expected_area,
        )

        accepted_points_count = sum(
            len(
                points,
            )
            for points in filtered_groups
        )

        logger.info(
            (
                "normative_search_score_filter "
                "queries=%s min_score=%.4f "
                "raw_points=%s accepted_points=%s "
                "filtered_points=%s"
            ),
            len(
                normalized_queries,
            ),
            self.min_score,
            raw_points_count,
            accepted_points_count,
            raw_points_count - accepted_points_count,
        )

        if protected_query_count is None:
            merged = self._merge_points(filtered_groups)
        else:
            # Базовая подборка и её IDs сохраняются даже при более высоком score новых тем.
            boundary = len(self._normalize_queries(queries[:protected_query_count]))
            merged = self._merge_points(filtered_groups[:boundary])
            existing = {point.point_id for point in merged}
            merged.extend(
                point
                for point in self._merge_points(filtered_groups[boundary:])
                if point.point_id not in existing
            )

        sources = self._build_sources(
            points=merged,
            source_prefix=source_prefix,
        )

        return NormativeSearchResult(
            queries=normalized_queries,
            sources=sources,
            embedding_model=self.embedding_model,
        )

    async def execute_grouped(
        self,
        queries: list[str],
        *,
        section_id: UUID | None = None,
        document_ids: list[UUID] | None = None,
        expected_area: CatalogArea = CatalogArea.NORMATIVE,
        source_prefix: str = "N",
        query_instruction: str = NORMATIVE_QUERY_INSTRUCTION,
        allow_unscoped: bool = True,
    ) -> tuple[
        NormativeSearchResult,
        ...,
    ]:
        """Ищет группы N за один embedding lifecycle.

        Порядок непустых входных queries сохраняется.

        Одинаковые query вычисляются только один раз,
        но результат возвращается в каждую исходную позицию.

        Источники разных queries никогда не объединяются:
        каждый result содержит только собственную Qdrant group.
        """
        normalized_queries = self._normalize_grouped_queries(
            queries,
        )

        if not normalized_queries:
            return ()

        started_at = asyncio.get_running_loop().time()

        scope = await self._resolve_scope(
            section_id=section_id,
            document_ids=document_ids,
            expected_area=expected_area,
            allow_unscoped=allow_unscoped,
        )

        if not allow_unscoped and scope is None:
            return self._empty_grouped_results(
                normalized_queries,
            )

        if scope is not None and not scope.document_ids:
            return self._empty_grouped_results(
                normalized_queries,
            )

        search_filter: VectorSearchFilter | None = None

        if scope is not None:
            search_filter = self._build_scope_filter(
                scope,
            )

        elif (
            expected_area is CatalogArea.NORMATIVE
            and self.unit_of_work_factory is not None
        ):
            ready_document_ids = await self._list_ready_document_ids(
                area=CatalogArea.NORMATIVE,
            )

            if not ready_document_ids:
                return self._empty_grouped_results(
                    normalized_queries,
                )

            search_filter = self._build_document_filter(
                ready_document_ids,
            )

        unique_queries = tuple(
            dict.fromkeys(
                normalized_queries,
            )
        )

        embedding_started_at = asyncio.get_running_loop().time()

        vectors = await self.embedding_provider.embed(
            unique_queries,
            instruction=query_instruction,
        )

        embedding_finished_at = asyncio.get_running_loop().time()

        if len(vectors) != len(unique_queries):
            raise EmbeddingProviderError(
                "Embedding provider вернул неверное количество "
                "vectors для grouped нормативного поиска.",
            )

        vector_started_at = asyncio.get_running_loop().time()

        groups = await self._search_vectors(
            vectors=vectors,
            search_filter=search_filter,
        )

        vector_finished_at = asyncio.get_running_loop().time()

        raw_points_count = sum(
            len(
                points,
            )
            for points in groups
        )

        filtered_groups = self._filter_normative_points(
            groups,
            expected_area=expected_area,
        )

        accepted_points_count = sum(
            len(
                points,
            )
            for points in filtered_groups
        )

        groups_by_query = dict(
            zip(
                unique_queries,
                filtered_groups,
                strict=True,
            )
        )

        groups_by_query = {
            query: self._merge_points((points,))
            for query, points in groups_by_query.items()
        }
        # Ограничиваем поиск текущей выборкой N. Пользовательские пакеты и опыт не смешиваем.
        if scope is not None and expected_area is CatalogArea.NORMATIVE:
            plans = {query: explicit_references(query) for query in unique_queries}
            references = tuple(
                dict.fromkeys(pair for pairs in plans.values() for pair in pairs)
            )
            if references:
                async with self.unit_of_work_factory() as uow:
                    clauses = await uow.requirements.find_clauses(
                        scope.section_id,
                        scope.document_ids,
                        references,
                        self.max_sources,
                    )
                indexed = clause_candidates(clauses, str(scope.section_id))
                for query, pairs in plans.items():
                    direct = [
                        point for pair in pairs for point in indexed.get(pair, ())
                    ]
                    if direct:
                        # Векторный score не присваивается адресному совпадению.
                        groups_by_query[query] = direct + groups_by_query[query]
                logger.info(
                    "normative_exact references=%d matched=%d rows=%d",
                    len(references),
                    len(indexed),
                    len(clauses),
                )

            topics = tuple(
                q
                for q, refs in plans.items()
                if not refs and len(set(re.findall(r"[а-яё]{3,}", q.casefold()))) >= 3
            )
            if topics:
                # Только групповой поиск. Оставляем место семантическим результатам.
                subjects = {q: topic_words(q) for q in topics}
                async with self.unit_of_work_factory() as uow:
                    matches = await uow.requirements.find_topics(
                        scope.section_id,
                        scope.document_ids,
                        tuple(dict.fromkeys(subjects.values())),
                        min(5, self.max_sources // 2),
                    )
                by_topic = {q: {} for q in subjects.values()}
                for query, row in matches:
                    for points in clause_candidates(
                        [row], str(scope.section_id)
                    ).values():
                        for point in points:
                            by_topic[query].setdefault(point.point_id, point)
                for query, subject in subjects.items():
                    exact = by_topic[subject]
                    if exact:
                        groups_by_query[query] = [
                            *exact.values(),
                            *(
                                p
                                for p in groups_by_query[query]
                                if p.point_id not in exact
                            ),
                        ]
                logger.info(
                    "normative_topics topics=%d matches=%d", len(topics), len(matches)
                )

        results = tuple(
            NormativeSearchResult(
                queries=(query,),
                sources=self._build_sources(
                    points=groups_by_query[query][: self.max_sources],
                    source_prefix=source_prefix,
                ),
                embedding_model=self.embedding_model,
            )
            for query in normalized_queries
        )

        finished_at = asyncio.get_running_loop().time()

        logger.info(
            (
                "normative_grouped_search "
                "queries=%s unique_queries=%s "
                "min_score=%.4f "
                "raw_points=%s accepted_points=%s "
                "filtered_points=%s "
                "embedding_ms=%.2f "
                "qdrant_ms=%.2f "
                "total_ms=%.2f"
            ),
            len(
                normalized_queries,
            ),
            len(
                unique_queries,
            ),
            self.min_score,
            raw_points_count,
            accepted_points_count,
            raw_points_count - accepted_points_count,
            (embedding_finished_at - embedding_started_at) * 1000,
            (vector_finished_at - vector_started_at) * 1000,
            (finished_at - started_at) * 1000,
        )

        return results

    async def _search_vectors(
        self,
        *,
        vectors: list[list[float,]],
        search_filter: VectorSearchFilter | None,
    ) -> tuple[
        list[VectorPoint,],
        ...,
    ]:
        """Выполняет independent Qdrant search для каждого vector."""
        if search_filter is None:
            groups = await asyncio.gather(
                *(
                    self.vector_store.search(
                        collection=self.collection,
                        vector=vector,
                        limit=self.top_k,
                    )
                    for vector in vectors
                )
            )

        else:
            groups = await asyncio.gather(
                *(
                    self.vector_store.search_filtered(
                        collection=self.collection,
                        vector=vector,
                        limit=self.top_k,
                        search_filter=search_filter,
                    )
                    for vector in vectors
                )
            )

        return tuple(
            groups,
        )

    def _filter_normative_points(
        self,
        groups: tuple[
            list[VectorPoint],
            ...,
        ],
        *,
        expected_area: CatalogArea,
    ) -> tuple[
        list[VectorPoint],
        ...,
    ]:
        """Фильтрует только N points по configured cosine threshold."""
        if expected_area is not CatalogArea.NORMATIVE or self.min_score <= 0.0:
            return groups

        return tuple(
            [point for point in points if point.score >= self.min_score]
            for points in groups
        )

    async def _resolve_scope(
        self,
        *,
        section_id: UUID | None,
        document_ids: list[UUID] | None,
        expected_area: CatalogArea,
        allow_unscoped: bool,
    ) -> NormativeSearchScope | None:
        """Валидирует selection snapshot против managed PostgreSQL catalog."""
        if section_id is None and document_ids is None:
            if allow_unscoped:
                return None

            return None

        if section_id is None or document_ids is None:
            raise NormativeSearchScopeError(
                "section_id и document_ids должны передаваться вместе.",
            )

        if self.unit_of_work_factory is None:
            raise NormativeSearchScopeError(
                "Managed normative catalog persistence не настроен.",
            )

        normalized_document_ids = self._normalize_document_ids(
            document_ids,
        )

        async with self.unit_of_work_factory() as unit_of_work:
            section = await unit_of_work.sections.get(
                section_id,
            )

            if section is None:
                raise NormativeSectionNotFoundError(
                    f"Раздел нормативной базы {section_id} не найден.",
                )

            documents = await unit_of_work.documents.list_by_ids(
                normalized_document_ids,
            )

        documents_by_id = {document.document_id: document for document in documents}

        missing_ids = [
            document_id
            for document_id in normalized_document_ids
            if document_id not in documents_by_id
        ]

        if missing_ids:
            missing_text = ", ".join(
                str(
                    document_id,
                )
                for document_id in missing_ids
            )

            if expected_area is CatalogArea.NORMATIVE:
                raise NormativeSearchScopeError(
                    f"Выбранные нормативные документы не найдены: {missing_text}.",
                )

            raise NormativeSearchScopeError(
                f"Выбранные пользовательские документы не найдены: {missing_text}.",
            )

        foreign_ids = [
            document.document_id
            for document in documents
            if document.section_id != section_id
        ]

        if foreign_ids:
            foreign_text = ", ".join(
                str(
                    document_id,
                )
                for document_id in foreign_ids
            )

            if expected_area is CatalogArea.NORMATIVE:
                raise NormativeSearchScopeError(
                    "Документы принадлежат другому "
                    "нормативному разделу: "
                    f"{foreign_text}.",
                )

            raise NormativeSearchScopeError(
                "Пользовательские документы принадлежат "
                "другому разделу: "
                f"{foreign_text}.",
            )

        wrong_area_ids = [
            document.document_id
            for document in documents
            if document.area is not expected_area
        ]

        if wrong_area_ids:
            wrong_area_text = ", ".join(
                str(
                    document_id,
                )
                for document_id in wrong_area_ids
            )

            raise NormativeSearchScopeError(
                f"Документы принадлежат другой области каталога: {wrong_area_text}.",
            )

        unavailable_ids = [
            document.document_id
            for document in documents
            if document.index_status is not IndexingStatus.READY
        ]

        if unavailable_ids:
            unavailable_text = ", ".join(
                str(
                    document_id,
                )
                for document_id in unavailable_ids
            )

            if expected_area is CatalogArea.NORMATIVE:
                raise NormativeSearchScopeConflictError(
                    "Документы ещё не готовы "
                    "к нормативному поиску: "
                    f"{unavailable_text}.",
                )

            raise NormativeSearchScopeConflictError(
                "Пользовательские документы ещё не готовы "
                f"к поиску: {unavailable_text}.",
            )

        return NormativeSearchScope(
            section_id=section_id,
            document_ids=normalized_document_ids,
        )

    async def _list_ready_document_ids(
        self,
        *,
        area: CatalogArea,
    ) -> tuple[
        UUID,
        ...,
    ]:
        """Возвращает READY document IDs заданной catalog area."""
        if self.unit_of_work_factory is None:
            return ()

        async with self.unit_of_work_factory() as unit_of_work:
            sections = await unit_of_work.sections.list_all()

            result: list[UUID] = []

            for section in sections:
                documents = await unit_of_work.documents.list_by_section(
                    section.section_id,
                )

                result.extend(
                    document.document_id
                    for document in documents
                    if (
                        document.area is area
                        and document.index_status is IndexingStatus.READY
                    )
                )

        return tuple(
            dict.fromkeys(
                result,
            )
        )

    @staticmethod
    def _normalize_document_ids(
        document_ids: list[UUID],
    ) -> tuple[
        UUID,
        ...,
    ]:
        """Удаляет duplicate document IDs, сохраняя порядок selection."""
        result: list[UUID] = []

        seen: set[UUID] = set()

        for document_id in document_ids:
            if document_id in seen:
                continue

            seen.add(
                document_id,
            )

            result.append(
                document_id,
            )

        return tuple(
            result,
        )

    @staticmethod
    def _build_scope_filter(
        scope: NormativeSearchScope,
    ) -> VectorSearchFilter:
        """Строит vector filter section + exact document IDs."""
        return VectorSearchFilter(
            must=(
                VectorSearchCondition(
                    key="section_id",
                    values=(
                        str(
                            scope.section_id,
                        ),
                    ),
                ),
                VectorSearchCondition(
                    key="document_id",
                    values=tuple(
                        str(
                            document_id,
                        )
                        for document_id in scope.document_ids
                    ),
                ),
            )
        )

    @staticmethod
    def _build_document_filter(
        document_ids: tuple[
            UUID,
            ...,
        ],
    ) -> VectorSearchFilter:
        """Строит catalog-wide filter по exact managed document IDs."""
        return VectorSearchFilter(
            must=(
                VectorSearchCondition(
                    key="document_id",
                    values=tuple(
                        str(
                            document_id,
                        )
                        for document_id in document_ids
                    ),
                ),
            )
        )

    @staticmethod
    def _normalize_queries(
        queries: list[str],
    ) -> tuple[str, ...]:
        """Нормализует и дедуплицирует retrieval queries."""
        result: list[str] = []

        seen: set[str] = set()

        for query in queries:
            normalized = query.strip()

            if not normalized or normalized in seen:
                continue

            seen.add(
                normalized,
            )

            result.append(
                normalized,
            )

        return tuple(
            result,
        )

    @staticmethod
    def _normalize_grouped_queries(
        queries: list[str],
    ) -> tuple[str, ...]:
        """Нормализует grouped queries без потери позиций и дублей."""
        return tuple(normalized for query in queries if (normalized := query.strip()))

    def _empty_grouped_results(
        self,
        queries: tuple[
            str,
            ...,
        ],
    ) -> tuple[
        NormativeSearchResult,
        ...,
    ]:
        """Возвращает пустую source group для каждого исходного query."""
        return tuple(
            NormativeSearchResult(
                queries=(query,),
                sources=(),
                embedding_model=self.embedding_model,
            )
            for query in queries
        )

    def _merge_points(
        self,
        groups: tuple[
            list[VectorPoint],
            ...,
        ],
    ) -> list[VectorPoint]:
        """Дедуплицирует Qdrant points и оставляет лучший score."""
        by_id: dict[
            str,
            VectorPoint,
        ] = {}

        for points in groups:
            for point in points:
                if not point.point_id:
                    continue

                previous = by_id.get(
                    point.point_id,
                )

                if previous is None or point.score > previous.score:
                    by_id[point.point_id] = point

        return sorted(
            by_id.values(),
            key=lambda point: point.score,
            reverse=True,
        )[: self.max_sources]

    def _build_sources(
        self,
        *,
        points: list[VectorPoint,],
        source_prefix: str,
    ) -> tuple[
        NormativeSource,
        ...,
    ]:
        """Преобразует независимую point group в sources."""
        return tuple(
            self._build_source(
                point,
                index=index,
                source_prefix=source_prefix,
            )
            for index, point in enumerate(
                points,
                start=1,
            )
        )

    @staticmethod
    def _build_source(
        point: VectorPoint,
        *,
        index: int,
        source_prefix: str,
    ) -> NormativeSource:
        """Преобразует vector payload в managed source."""
        payload = point.payload

        return NormativeSource(
            source_id=f"{source_prefix}{index}",
            point_id=point.point_id,
            atomic_requirement=payload.get("atomic_requirement")
            if point.score == 0.0
            else None,
            score=round(
                point.score,
                4,
            ),
            document_id=SearchNormative._optional_string(
                payload.get(
                    "document_id",
                )
            ),
            section_id=SearchNormative._optional_string(
                payload.get(
                    "section_id",
                )
            ),
            category_id=SearchNormative._optional_string(
                payload.get(
                    "category_id",
                )
            ),
            source_sha256=SearchNormative._optional_string(
                payload.get(
                    "source_sha256",
                )
            ),
            source_file=SearchNormative._optional_string(
                payload.get(
                    "source_file",
                )
            ),
            source_path=SearchNormative._optional_string(
                payload.get(
                    "source_path",
                )
            ),
            page=SearchNormative._page_value(
                payload.get(
                    "page",
                )
            ),
            chunk_index=SearchNormative._page_value(
                payload.get(
                    "chunk_index",
                )
            ),
            text=str(
                payload.get(
                    "text",
                    "",
                )
                or ""
            ),
        )

    @staticmethod
    def _optional_string(
        value: Any,
    ) -> str | None:
        """Преобразует optional payload value в string."""
        if value is None:
            return None

        return str(
            value,
        )

    @staticmethod
    def _page_value(
        value: Any,
    ) -> int | str | None:
        """Нормализует page/chunk payload value."""
        if isinstance(
            value,
            (
                int,
                str,
            ),
        ):
            return value

        return None
