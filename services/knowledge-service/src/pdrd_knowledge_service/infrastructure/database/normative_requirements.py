# services/knowledge-service/src/pdrd_knowledge_service/infrastructure/database/normative_requirements.py

"""SQL-репозиторий атомарных нормативов без собственных commit и внешних вызовов."""

from uuid import UUID

from sqlalchemy import String, cast, delete, func, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from pdrd_knowledge_service.application.normative_generation_integrity import (
    NormativeGenerationIntegrityError,
)
from pdrd_knowledge_service.domain.normative_requirements import (
    NormativeRequirement,
    NormativeStatusEvidence,
)
from pdrd_knowledge_service.infrastructure.database.models import (
    NormativeDocumentModel as Document,
)
from pdrd_knowledge_service.infrastructure.database.models import (
    NormativeRequirementGenerationModel as Generation,
)
from pdrd_knowledge_service.infrastructure.database.models import (
    NormativeRequirementModel as Requirement,
)
from pdrd_knowledge_service.infrastructure.database.models import (
    NormativeStatusEvidenceModel as Evidence,
)


class SqlAlchemyNormativeRequirementRepository:
    """Все изменения защищаются блокировкой документа в вызывающем use case."""

    def __init__(self, session: AsyncSession):
        """Использует session существующей UOW каталога."""
        self.session = session

    async def lock_admission(self) -> None:
        """Глобальная транзакционная блокировка не держится во время извлечения PDF."""
        await self.session.execute(text("SELECT pg_advisory_xact_lock(7342670319821)"))

    async def in_flight(self, exclude_generation_id=None) -> int:
        """Ожидающие admission намерения не занимают worker-слоты."""
        statement = (
            select(func.count())
            .select_from(Generation)
            .where(
                Generation.state.in_(("queued", "building")),
                Generation.payload["dispatch_pending"].as_boolean().is_not(True),
            )
        )
        if exclude_generation_id:
            statement = statement.where(Generation.id != UUID(exclude_generation_id))
        return int(await self.session.scalar(statement) or 0)

    async def latest_generation(self, document_id, fingerprint=None):
        """JSON-время обновления задаётся единым UTC-форматом application-слоем."""
        statement = select(Generation).where(
            Generation.document_id == UUID(document_id)
        )
        if fingerprint:
            statement = statement.where(
                or_(
                    Generation.payload["fingerprint"].as_string() == fingerprint,
                    Generation.id == UUID(fingerprint),
                )
            )
        row = await self.session.scalar(
            statement.order_by(
                Generation.payload["updated_at"].as_string().desc(),
                Generation.id.desc(),
            ).limit(1)
        )
        return self._generation(row)

    async def clear_unpublished(self, generation_id):
        """Рабочий активный каталог не удаляется при повторе неудачной попытки."""
        generation = await self.get_generation(generation_id)
        if generation is None or generation["active"] or generation["state"] == "ready":
            raise ValueError("Нельзя очищать опубликованное поколение.")
        await self.session.execute(
            delete(Requirement).where(Requirement.generation_id == UUID(generation_id))
        )

    async def unpublished_generations(self, document_id):
        """Опубликованный каталог не участвует в отмене устаревших рабочих попыток."""
        rows = await self.session.scalars(
            select(Generation).where(
                Generation.document_id == UUID(document_id),
                Generation.state.in_(("queued", "building")),
            )
        )
        return [self._generation(row) for row in rows]

    @staticmethod
    def _generation(row):
        """Читает active отдельно от исторического JSON snapshot."""
        return (
            {**row.payload, "active": row.active, "state": row.state} if row else None
        )

    async def get_generation(self, generation_id: str) -> dict | None:
        """Читает поколение по устойчивому UUID."""
        return self._generation(await self.session.get(Generation, UUID(generation_id)))

    async def active_generation(self, document_id: str) -> dict | None:
        """Возвращает лишь полностью опубликованное поколение."""
        row = await self.session.scalar(
            select(Generation).where(
                Generation.document_id == UUID(document_id), Generation.active
            )
        )
        return self._generation(row)

    async def save_generation(self, generation: dict) -> None:
        """Идемпотентно сохраняет lifecycle после блокировки документа."""
        values = {
            "id": UUID(generation["generation_id"]),
            "document_id": UUID(generation["document_id"]),
            "state": generation["state"],
            "active": generation["active"],
            "payload": generation,
        }
        statement = insert(Generation).values(**values)
        await self.session.execute(
            statement.on_conflict_do_update(index_elements=[Generation.id], set_=values)
        )

    async def write_batch(
        self,
        generation_id: str,
        offset: int,
        requirements: tuple[NormativeRequirement, ...],
    ) -> None:
        """Пишет только ограниченную порцию без изменения опубликованного поколения."""
        if not requirements:
            return
        values = [
            {
                "generation_id": UUID(generation_id),
                "requirement_id": item.requirement_id,
                "ordinal": offset + index,
                "payload": item.as_dict(),
            }
            for index, item in enumerate(requirements)
        ]
        statement = insert(Requirement).values(values)
        await self.session.execute(
            statement.on_conflict_do_update(
                index_elements=[Requirement.generation_id, Requirement.requirement_id],
                set_={
                    "ordinal": statement.excluded.ordinal,
                    "payload": statement.excluded.payload,
                },
            )
        )

    async def publish(self, generation: dict) -> None:
        """Переключает active в одной транзакции; старые поколения остаются доступными."""
        await self.session.execute(
            update(Generation)
            .where(
                Generation.document_id == UUID(generation["document_id"]),
                Generation.active,
                Generation.id != UUID(generation["generation_id"]),
            )
            .values(active=False)
        )
        await self.save_generation({**generation, "state": "ready", "active": True})

    async def list_requirements(
        self, generation_id: str, offset: int, limit: int
    ) -> list[dict]:
        """Пагинация закрепляется за поколением, не смешивая редакции между запросами."""
        rows = await self.session.execute(
            select(Requirement.ordinal, Requirement.payload)
            .where(Requirement.generation_id == UUID(generation_id))
            .order_by(Requirement.ordinal)
            .offset(offset)
            .limit(limit)
        )
        result = []
        for expected, row in enumerate(rows, offset):
            if row.ordinal != expected:
                raise NormativeGenerationIntegrityError(
                    "Последовательность ordinal атомарного поколения повреждена."
                )
            result.append(row.payload)
        return result

    async def find_clauses(self, section_id, document_ids, references, limit):
        """Сверяет область, редакцию и SHA в том же запросе, что и адрес пункта."""
        if not document_ids or not references:
            return []
        code = Generation.payload["manifest"]["document_code"].astext
        clause = Requirement.payload["clause"].astext
        ranked = (
            select(
                Requirement.payload,
                Requirement.generation_id,
                func.row_number()
                .over(
                    partition_by=(code, clause),
                    order_by=(Generation.document_id, Requirement.ordinal),
                )
                .label("position"),
            )
            .select_from(Generation)
            .join(Document, Document.id == Generation.document_id)
            .join(Requirement, Requirement.generation_id == Generation.id)
            .where(
                Generation.document_id.in_(document_ids),
                Generation.active,
                Generation.state == "ready",
                Document.section_id == section_id,
                Document.catalog_area == "normative",
                Document.index_status == "ready",
                Generation.payload["source_sha256"].astext == Document.sha256,
                code.in_({pair[0] for pair in references}),
                tuple_(code, clause).in_(references),
                Requirement.payload["document_code"].astext == code,
                Requirement.payload["document_id"].astext == cast(Document.id, String),
                Requirement.payload["source_sha256"].astext == Document.sha256,
            )
        ).subquery()
        rows = await self.session.execute(
            select(ranked.c.payload, ranked.c.generation_id)
            .where(ranked.c.position <= limit)
            .order_by(ranked.c.position)
        )
        return [
            {**payload, "generation_id": str(generation)}
            for payload, generation in rows
        ]

    async def find_topics(self, section_id, document_ids, questions, limit):
        """Разбирает корпус один раз на пакет, разделяет одинаковые пункты разных редакций."""
        if not document_ids or not questions or limit < 1:
            return []
        rows = await self.session.execute(
            text(
                """
                WITH selected AS MATERIALIZED (
                 SELECT g.id, g.document_id, d.sha256, g.payload->'manifest'->>'document_code' AS code
                 FROM knowledge.normative_requirement_generations g
                 JOIN knowledge.normative_documents d ON d.id=g.document_id
                 WHERE d.section_id=:section AND d.catalog_area='normative'
                   AND d.id=ANY(CAST(:documents AS uuid[])) AND d.index_status='ready'
                   AND coalesce(g.payload->'manifest'->>'document_code','') ~ '[0-9]{4}$'
                   AND g.active AND g.state='ready' AND g.payload->>'source_sha256'=d.sha256
                ), questions AS MATERIALIZED (
                 SELECT DISTINCT q, tsvector_to_array(to_tsvector('russian',q)) AS words
                 FROM unnest(CAST(:questions AS text[])) AS q
                ), extracted AS NOT MATERIALIZED (
                 SELECT r.generation_id, r.requirement_id, r.ordinal, s.code,
                        t.clause, t.source_text AS quote
                 FROM selected s JOIN knowledge.normative_requirements r ON r.generation_id=s.id
                 CROSS JOIN LATERAL jsonb_to_record(r.payload) AS t(
                    document_id text,source_sha256 text, document_code text,
                    edition text,clause text,source_text text)
                 WHERE t.document_id=CAST(s.document_id AS text) AND t.source_sha256=s.sha256
                   AND t.document_code=s.code AND t.edition=right(s.code,4) AND t.clause<>''
                ), passages AS (
                 SELECT DISTINCT ON (generation_id,clause,quote) *
                 FROM extracted ORDER BY generation_id,clause,quote,ordinal,requirement_id
                ), corpus AS MATERIALIZED (
                 SELECT generation_id, requirement_id, ordinal, code, clause,
                        tsvector_to_array(to_tsvector('russian',quote)) AS words,
                        tsvector_to_array(to_tsvector('russian',left(quote,250))) AS lead,
                        tsvector_to_array(to_tsvector('russian',left(quote,38))) AS subject
                 FROM passages
                ), scored AS MATERIALIZED (
                 SELECT q,c.generation_id,c.requirement_id,c.ordinal,c.code,c.clause,
                        cardinality(c.words) AS word_count, cardinality(t.words) AS size,
                        (SELECT count(*) FROM unnest(t.words) w WHERE w=ANY(c.words)) AS hits,
                        (SELECT count(*) FROM unnest(t.words) w WHERE w=ANY(c.lead)) AS early,
                        (SELECT count(*) FROM unnest(t.words) w WHERE w=ANY(c.subject)) AS head_hits
                 FROM questions t CROSS JOIN corpus c
                 WHERE cardinality(t.words)>=2 AND c.words && t.words
                ), per_clause AS (
                 SELECT DISTINCT ON (q,code,clause) *
                 FROM scored
                 WHERE hits>=least(3,size) AND hits*5>=size*3
                 ORDER BY q,code,clause,early DESC,hits DESC,head_hits DESC,word_count,ordinal,requirement_id
                ), ranked AS (
                 SELECT *,row_number() OVER (PARTITION BY q ORDER BY early DESC,hits DESC,head_hits DESC,
                                      word_count,code,clause) AS pos
                 FROM per_clause
                )
                SELECT k.q, r.payload, r.generation_id
                FROM ranked k JOIN knowledge.normative_requirements r
                 ON r.generation_id=k.generation_id AND r.requirement_id=k.requirement_id
                WHERE pos<=:top ORDER BY k.q,pos
                """
            ),
            {
                "section": section_id,
                "documents": list(document_ids),
                "questions": list(questions),
                "top": limit,
            },
        )
        return [(q, {**payload, "generation_id": str(gen)}) for q, payload, gen in rows]

    async def count_requirements(self, generation_id: str) -> int:
        """Проверяет число записанных атомов перед публикацией."""
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(Requirement)
                .where(Requirement.generation_id == UUID(generation_id))
            )
            or 0
        )

    async def status_evidence(
        self, document_id: str, source_sha256: str
    ) -> tuple[NormativeStatusEvidence, ...]:
        """Отделяет свидетельства разных исходных документов и их содержимого."""
        rows = await self.session.scalars(
            select(Evidence.payload)
            .where(
                Evidence.document_id == UUID(document_id),
                Evidence.source_sha256 == source_sha256,
            )
            .order_by(Evidence.id)
        )
        return tuple(
            NormativeStatusEvidence(
                **{**row, "clause_scope": tuple(row["clause_scope"])}
            )
            for row in rows
        )

    async def add_status_evidence(self, evidence: NormativeStatusEvidence) -> None:
        """Повтор записи одного подтверждения не создаёт дубликаты журнала."""
        await self.session.execute(
            insert(Evidence)
            .values(
                id=UUID(evidence.evidence_id),
                document_id=UUID(evidence.document_id),
                source_sha256=evidence.source_sha256,
                payload=evidence.as_dict(),
            )
            .on_conflict_do_nothing(index_elements=[Evidence.id])
        )
