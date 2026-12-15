# services/knowledge-service/tests/unit/test_normative_grouped_search.py

"""Unit и synthetic-load tests grouped normative retrieval."""

from typing import Any

import pytest
from pdrd_knowledge_service.application.use_cases.normative import (
    NORMATIVE_QUERY_INSTRUCTION,
    SearchNormative,
)
from pdrd_knowledge_service.domain.normative_catalog import (
    CatalogArea,
)
from pdrd_knowledge_service.domain.search import (
    NormativeSearchResult,
    NormativeSource,
    VectorPoint,
    VectorSearchFilter,
)
from pdrd_knowledge_service.transport.http.routers.search import (
    search_normative_grouped,
)
from pdrd_knowledge_service.transport.http.schemas.search import (
    NormativeSearchRequest,
)


class FakeSearchNormative:
    """Fake grouped normative use case HTTP route tests."""

    def __init__(
        self,
    ) -> None:
        """Создаёт журнал batch-вызовов."""
        self.calls: list[
            tuple[
                str,
                ...,
            ]
        ] = []

    async def execute_grouped(
        self,
        queries: list[str],
        *,
        section_id: Any = None,
        document_ids: Any = None,
    ) -> tuple[
        NormativeSearchResult,
        ...,
    ]:
        """Возвращает отдельную source group для каждой позиции."""
        assert section_id is None
        assert document_ids is None

        self.calls.append(
            tuple(
                queries,
            )
        )

        return tuple(
            NormativeSearchResult(
                queries=(query.strip(),),
                sources=(
                    NormativeSource(
                        source_id="N1",
                        point_id=f"point-{index}",
                        score=0.9,
                        document_id=f"document-{index}",
                        section_id="section",
                        category_id=None,
                        source_sha256=(
                            str(
                                index,
                            )
                            * 64
                        ),
                        source_file=f"norm-{index}.pdf",
                        source_path=None,
                        page=index,
                        chunk_index=index,
                        text=(f"Требование для {query.strip()}."),
                    ),
                ),
                embedding_model="test-embedding",
            )
            for index, query in enumerate(
                (query for query in queries if query.strip()),
                start=1,
            )
        )


class FakeContainer:
    """Минимальный fake ApplicationContainer."""

    def __init__(
        self,
        search_normative: FakeSearchNormative,
    ) -> None:
        """Сохраняет fake use case."""
        self.search_normative = search_normative


class RecordingEmbeddingProvider:
    """Fake provider с журналом embedding batch calls."""

    def __init__(
        self,
    ) -> None:
        """Создаёт журнал."""
        self.calls: list[
            tuple[
                str,
                ...,
            ]
        ] = []

        self.instructions: list[str | None] = []

    async def embed(
        self,
        texts: tuple[str, ...],
        *,
        instruction: str | None,
    ) -> list[list[float,]]:
        """Возвращает deterministic vector каждому уникальному query."""
        self.calls.append(
            texts,
        )

        self.instructions.append(
            instruction,
        )

        return [
            [
                float(
                    index,
                )
            ]
            for index in range(
                1,
                len(
                    texts,
                )
                + 1,
            )
        ]

    async def is_ready(
        self,
    ) -> bool:
        """Возвращает readiness."""
        return True


class RecordingVectorStore:
    """Fake Qdrant с отдельным point для каждого vector."""

    def __init__(
        self,
    ) -> None:
        """Создаёт журналы."""
        self.search_vectors: list[
            tuple[
                float,
                ...,
            ]
        ] = []

        self.filtered_vectors: list[
            tuple[
                float,
                ...,
            ]
        ] = []

    async def search(
        self,
        *,
        collection: str,
        vector: list[float],
        limit: int,
    ) -> list[VectorPoint]:
        """Возвращает source, соответствующий номеру vector."""
        assert collection == "normative-test"
        assert limit == 4

        self.search_vectors.append(
            tuple(
                vector,
            )
        )

        index = int(
            vector[0],
        )

        return [
            VectorPoint(
                point_id=f"point-{index}",
                score=0.9,
                payload={
                    "document_id": f"document-{index}",
                    "section_id": "section",
                    "source_file": f"norm-{index}.pdf",
                    "page": index,
                    "chunk_index": index,
                    "text": f"Требование {index}.",
                },
            )
        ]

    async def search_filtered(
        self,
        *,
        collection: str,
        vector: list[float],
        limit: int,
        search_filter: VectorSearchFilter,
    ) -> list[VectorPoint]:
        """Сохраняет filtered вызов и использует тот же fixture."""
        assert search_filter.must

        self.filtered_vectors.append(
            tuple(
                vector,
            )
        )

        return await self.search(
            collection=collection,
            vector=vector,
            limit=limit,
        )

    async def is_ready(
        self,
    ) -> bool:
        """Возвращает readiness."""
        return True

    async def collection_exists(
        self,
        collection: str,
    ) -> bool:
        """Возвращает существование collection."""
        return collection == "normative-test"


class ThresholdVectorStore(RecordingVectorStore):
    """Fake Qdrant с points по обе стороны retrieval threshold."""

    async def search(
        self,
        *,
        collection: str,
        vector: list[float],
        limit: int,
    ) -> list[VectorPoint]:
        """Возвращает high, boundary и low score points."""
        assert collection == "normative-test"
        assert limit == 4

        self.search_vectors.append(
            tuple(
                vector,
            )
        )

        return [
            VectorPoint(
                point_id="high",
                score=0.51,
                payload={
                    "document_id": "document-high",
                    "section_id": "section",
                    "source_file": "high.pdf",
                    "page": 1,
                    "chunk_index": 1,
                    "text": "Прямо применимое требование.",
                },
            ),
            VectorPoint(
                point_id="boundary",
                score=0.48,
                payload={
                    "document_id": "document-boundary",
                    "section_id": "section",
                    "source_file": "boundary.pdf",
                    "page": 2,
                    "chunk_index": 2,
                    "text": "Требование на границе порога.",
                },
            ),
            VectorPoint(
                point_id="low",
                score=0.4799,
                payload={
                    "document_id": "document-low",
                    "section_id": "section",
                    "source_file": "low.pdf",
                    "page": 3,
                    "chunk_index": 3,
                    "text": "Слабое тематическое совпадение.",
                },
            ),
        ]


def _use_case(
    *,
    embedding: RecordingEmbeddingProvider,
    vector_store: RecordingVectorStore,
    min_score: float = 0.0,
) -> SearchNormative:
    """Создаёт grouped SearchNormative fixture."""
    return SearchNormative(
        embedding_provider=embedding,
        vector_store=vector_store,
        collection="normative-test",
        embedding_model="test-embedding",
        top_k=4,
        max_sources=12,
        min_score=min_score,
    )


async def test_grouped_route_calls_application_batch_once() -> None:
    """HTTP route не запускает use case по одному finding."""
    search = FakeSearchNormative()

    response = await search_normative_grouped(
        NormativeSearchRequest(
            queries=[
                "маркировка",
                "заземление",
                "маркировка",
            ]
        ),
        FakeContainer(
            search,
        ),  # type: ignore[arg-type]
    )

    assert search.calls == [
        (
            "маркировка",
            "заземление",
            "маркировка",
        ),
    ]

    assert (
        len(
            response.results,
        )
        == 3
    )

    assert response.results[0].query == "маркировка"

    assert response.results[1].query == "заземление"

    assert response.results[2].query == "маркировка"

    assert response.results[0].sources[0].point_id == "point-1"

    assert response.results[1].sources[0].point_id == "point-2"

    assert response.results[2].sources[0].point_id == "point-3"


async def test_grouped_use_case_embeds_unique_queries_once() -> None:
    """Дубли не требуют повторного embedding, но позиции сохраняются."""
    embedding = RecordingEmbeddingProvider()

    vector_store = RecordingVectorStore()

    results = await _use_case(
        embedding=embedding,
        vector_store=vector_store,
    ).execute_grouped(
        [
            " маркировка ",
            "заземление",
            "маркировка",
            "",
        ]
    )

    assert embedding.calls == [
        (
            "маркировка",
            "заземление",
        ),
    ]

    assert embedding.instructions == [
        NORMATIVE_QUERY_INSTRUCTION,
    ]

    assert vector_store.search_vectors == [
        (1.0,),
        (2.0,),
    ]

    assert (
        len(
            results,
        )
        == 3
    )

    assert tuple(result.queries for result in results) == (
        ("маркировка",),
        ("заземление",),
        ("маркировка",),
    )

    first = results[0].sources

    second = results[1].sources

    third = results[2].sources

    assert first[0].point_id == "point-1"

    assert second[0].point_id == "point-2"

    assert third[0].point_id == "point-1"

    assert first == third

    assert first != second

    assert first[0].source_id == "N1"

    assert second[0].source_id == "N1"


async def test_grouped_use_case_never_merges_source_groups() -> None:
    """Sources одного query не протекают в другой finding."""
    embedding = RecordingEmbeddingProvider()

    vector_store = RecordingVectorStore()

    results = await _use_case(
        embedding=embedding,
        vector_store=vector_store,
    ).execute_grouped(
        [
            "маркировка кабелей",
            "защитное заземление",
        ]
    )

    assert (
        len(
            results,
        )
        == 2
    )

    assert {source.point_id for source in results[0].sources} == {
        "point-1",
    }

    assert {source.point_id for source in results[1].sources} == {
        "point-2",
    }


async def test_normative_min_score_filters_primary_search() -> None:
    """Primary N retrieval отбрасывает points ниже configured threshold."""
    embedding = RecordingEmbeddingProvider()

    vector_store = ThresholdVectorStore()

    result = await _use_case(
        embedding=embedding,
        vector_store=vector_store,
        min_score=0.48,
    ).execute(
        [
            "первичный поиск нормативного требования",
        ]
    )

    assert tuple(source.point_id for source in result.sources) == (
        "high",
        "boundary",
    )


async def test_normative_min_score_filters_grouped_search() -> None:
    """Grouped N enrichment использует тот же threshold."""
    embedding = RecordingEmbeddingProvider()

    vector_store = ThresholdVectorStore()

    results = await _use_case(
        embedding=embedding,
        vector_store=vector_store,
        min_score=0.48,
    ).execute_grouped(
        [
            "проверить нормативное основание",
        ]
    )

    assert (
        len(
            results,
        )
        == 1
    )

    assert tuple(source.point_id for source in results[0].sources) == (
        "high",
        "boundary",
    )


async def test_normative_min_score_does_not_filter_user_package_area() -> None:
    """N threshold не затрагивает U retrieval через managed SearchNormative."""
    embedding = RecordingEmbeddingProvider()

    vector_store = ThresholdVectorStore()

    result = await _use_case(
        embedding=embedding,
        vector_store=vector_store,
        min_score=0.48,
    ).execute(
        [
            "поиск требования пользовательского пакета",
        ],
        expected_area=CatalogArea.USER_PACKAGE,
    )

    assert tuple(source.point_id for source in result.sources) == (
        "high",
        "boundary",
        "low",
    )


def test_normative_min_score_must_be_bounded() -> None:
    """Некорректный N threshold отклоняется при сборке use case."""
    embedding = RecordingEmbeddingProvider()

    vector_store = RecordingVectorStore()

    with pytest.raises(
        ValueError,
        match="min_score",
    ):
        _use_case(
            embedding=embedding,
            vector_store=vector_store,
            min_score=1.01,
        )


async def test_fifty_grouped_queries_use_one_embedding_batch() -> None:
    """Synthetic load: 50 findings не создают 50 model lifecycles."""
    embedding = RecordingEmbeddingProvider()

    vector_store = RecordingVectorStore()

    queries = [
        f"Проверка требования {index}"
        for index in range(
            1,
            51,
        )
    ]

    results = await _use_case(
        embedding=embedding,
        vector_store=vector_store,
    ).execute_grouped(
        queries,
    )

    assert (
        len(
            embedding.calls,
        )
        == 1
    )

    assert (
        len(
            embedding.calls[0],
        )
        == 50
    )

    assert embedding.calls[0] == tuple(
        queries,
    )

    assert (
        len(
            vector_store.search_vectors,
        )
        == 50
    )

    assert (
        len(
            results,
        )
        == 50
    )

    assert tuple(result.queries[0] for result in results) == tuple(
        queries,
    )

    assert tuple(result.sources[0].point_id for result in results) == tuple(
        f"point-{index}"
        for index in range(
            1,
            51,
        )
    )


def test_exact_clause_requires_document_revision_and_explicit_clause_address():
    """Похожие номера, разные редакции, две нормы и обратная запись ссылки."""
    from pdrd_knowledge_service.domain.normative_references import explicit_references

    assert explicit_references(
        "СП 8.13130.2020, п. 6.1 и п. 9.2 ГОСТ Р 21.101–2026"
    ) == (("СП 8.13130.2020", "6.1"), ("ГОСТ Р 21.101-2026", "9.2"))
    for partial in ("п. 5.2", "СП 8.13130, п. 5.2", "СП 8.13130.2020 расход 5.2 л/с"):
        assert not explicit_references(partial)


async def test_exact_candidates_pinned_to_selection_and_only_addressed_query():
    """Запрошенный пункт дополняет векторный результат и не объявляется доказательством."""
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from ..atomic_normative_support import document
    from ..unit.test_normative_batch_resilience import atomic_rows

    doc = document()
    row = next(r for r in atomic_rows() if r.clause == "5.1").as_dict()
    assert row["clause"] == "5.1"
    lookup = AsyncMock(return_value=[row, dict(row, edition="2024")])
    topic = "насосы и обеспечение резерва подачи воды"
    blind = AsyncMock(
        return_value=[(topic, dict(row, edition="2024")), (topic, row), (topic, row)]
    )
    data = SimpleNamespace(
        sections=SimpleNamespace(get=AsyncMock(return_value=True)),
        documents=SimpleNamespace(list_by_ids=AsyncMock(return_value=[doc])),
        requirements=SimpleNamespace(find_clauses=lookup, find_topics=blind),
    )
    uow = MagicMock()
    uow.__aenter__.return_value = data
    use_case = replace(
        _use_case(
            embedding=RecordingEmbeddingProvider(), vector_store=RecordingVectorStore()
        ),
        unit_of_work_factory=lambda: uow,
    )
    exact = "п. 5.1 СП 99.13330.2026"
    result = await use_case.execute_grouped(
        [exact, "Соответствие сигнализации", exact, topic, topic],
        section_id=doc.section_id,
        document_ids=[doc.document_id],
    )
    lookup.assert_awaited_once_with(
        doc.section_id, (doc.document_id,), (("СП 99.13330.2026", "5.1"),), 12
    )
    assert result[0] == result[2]
    first = result[0].sources[0]
    assert first.score == 0 and first.source_sha256 == doc.sha256 and first.page == 1
    assert first.point_id == row["point_id"]
    assert all(item.point_id != first.point_id for item in result[1].sources)
    blind.assert_awaited_once_with(doc.section_id, (doc.document_id,), (topic,), 5)
    assert result[3] == result[4]
    assert result[3].sources[0] == first
    assert sum(s.point_id == first.point_id for s in result[3].sources) == 1
