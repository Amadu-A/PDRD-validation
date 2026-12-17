# services/analysis-service/src/pdrd_analysis_service/infrastructure/normative_requirements.py

"""Полная пагинация Knowledge с контролем scope, версии, полноты и отмены."""

import hashlib
import json
import logging
import re
import zlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import UUID

import httpx

from pdrd_analysis_service.application.ports.normative_requirements import (
    AtomicNormativeDocument,
    NormativeRequirementsUnavailable,
)


def _map_text(value, transform):
    """Преобразует только строковые значения JSON без изменения ключей, чисел и null."""
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, dict):
        return {key: _map_text(item, transform) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_text(item, transform) for item in value]
    return value


def _restore_snapshot(payload: bytes) -> tuple[dict, ...]:
    """Распаковывает собственные байты, оставляя строки общими, а списки и объекты раздельными."""
    strings, encoded = json.loads(zlib.decompress(payload))
    return tuple(_map_text(row, lambda index: strings[int(index)]) for row in encoded)


@dataclass(frozen=True, slots=True)
class HttpNormativeRequirementsReader:
    """Использует существующий Knowledge API, не изменяя каталог или shared runtime."""

    base_url: str
    timeout_seconds: float = 30.0
    transport: httpx.AsyncBaseTransport | None = None

    _versions: OrderedDict = field(
        default_factory=OrderedDict, init=False, repr=False, compare=False
    )

    def _remember(self, key, rows):
        """Изолирует снимок от изменяемых словарей потребителя, ограничивает память экземпляра."""
        limit = 48 * 1024 * 1024
        # Сжатие повторяющихся фрагментов позволяет не вытеснять весь раздел одним томом.
        # Строки заменяем строковыми индексами только внутри закрытого снимка.
        # Не сериализуем сотни копий одного контекста статьи до сжатия.
        strings = {}

        def index(text):
            return str(strings.setdefault(text, len(strings)))

        compact = _map_text(rows, index)
        raw = json.dumps(
            (list(strings), compact), ensure_ascii=False, separators=(",", ":")
        ).encode()
        if len(raw) > 128 * 1024 * 1024:
            return
        payload = zlib.compress(raw, 1)
        if len(payload) > limit:
            return
        self._versions[key] = payload
        logging.getLogger(__name__).info(
            "nfirst_cache action=store rows=%d bytes=%d cache_bytes=%d",
            len(rows),
            len(raw),
            len(payload),
        )
        while (
            sum(map(len, self._versions.values())) > limit or len(self._versions) > 32
        ):
            self._versions.popitem(last=False)

    async def load(
        self,
        *,
        section_id: str,
        document_id: str,
        generation_id: str | None,
        assessed_on: str,
        check_cancellation: Callable[[], Awaitable[None]],
    ) -> AtomicNormativeDocument:
        """Не возвращает частичный корпус как полный при обрыве или смене поколения."""
        rows, seen = [], set()
        shared_text = {}

        def intern_text(text):
            return shared_text.setdefault(text, text) if len(text) > 160 else text

        digest = hashlib.sha256()
        offset, manifest = 0, None
        cache_key = None
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                transport=self.transport,
            ) as client:
                await check_cancellation()
                response = await client.get(
                    f"/internal/v1/normative/sections/{section_id}/documents"
                )
                response.raise_for_status()
                documents = response.json()
                if not isinstance(documents, list) or not any(
                    str(item.get("document_id")) == document_id
                    and str(item.get("section_id")) == section_id
                    for item in documents
                    if isinstance(item, dict)
                ):
                    raise NormativeRequirementsUnavailable(
                        "document_outside_selected_section"
                    )
                while True:
                    await check_cancellation()
                    params = {
                        "offset": offset,
                        "limit": 200,
                        "assessed_on": assessed_on,
                    }
                    if generation_id:
                        params["generation_id"] = generation_id
                    response = await client.get(
                        f"/internal/v1/normative/documents/{document_id}/requirements",
                        params=params,
                    )
                    response.raise_for_status()
                    data = response.json()
                    if (
                        not isinstance(data, dict)
                        or data.get("document_id") != document_id
                        or data.get("state") != "ready"
                    ):
                        raise NormativeRequirementsUnavailable(
                            "invalid_atomic_generation"
                        )
                    try:
                        UUID(data.get("generation_id", ""))
                    except (ValueError, TypeError, AttributeError) as error:
                        raise NormativeRequirementsUnavailable(
                            "invalid_atomic_generation_id"
                        ) from error
                    if (
                        not isinstance(data.get("source_sha256"), str)
                        or not re.fullmatch(r"[0-9a-f]{64}", data["source_sha256"])
                        or not isinstance(data.get("extractor_version"), str)
                        or not data["extractor_version"]
                        or not isinstance(data.get("status_evidence"), list)
                        or type(data.get("count")) is not int
                        or data["count"] < 0
                    ):
                        raise NormativeRequirementsUnavailable(
                            "invalid_atomic_manifest"
                        )
                    identity = {
                        key: data.get(key)
                        for key in (
                            "generation_id",
                            "document_id",
                            "source_sha256",
                            "extractor_version",
                            "count",
                            "status_evidence",
                            "manifest",
                        )
                    }
                    if data.get("manifest") is not None and not isinstance(
                        data["manifest"], dict
                    ):
                        raise NormativeRequirementsUnavailable(
                            "invalid_atomic_source_manifest"
                        )
                    if (manifest is not None and identity != manifest) or (
                        generation_id and data.get("generation_id") != generation_id
                    ):
                        raise NormativeRequirementsUnavailable(
                            "atomic_generation_changed"
                        )
                    manifest = identity
                    generation_id = data["generation_id"]
                    batch = data.get("requirements")
                    if (
                        not isinstance(batch, list)
                        or type(data.get("offset")) is not int
                        or data["offset"] != offset
                        or offset + len(batch) > data["count"]
                    ):
                        raise NormativeRequirementsUnavailable(
                            "invalid_atomic_pagination"
                        )
                    for row in batch:
                        if (
                            not isinstance(row, dict)
                            or not all(
                                isinstance(row.get(key), str) and row[key]
                                for key in (
                                    "requirement_id",
                                    "point_id",
                                    "text",
                                    "source_text",
                                    "source_file",
                                )
                            )
                            or not all(
                                isinstance(row.get(key), str)
                                for key in (
                                    "clause",
                                    "subclause",
                                    "edition",
                                    "document_code",
                                    "object_type",
                                )
                            )
                            or not all(
                                isinstance(row.get(key), list)
                                and all(isinstance(value, str) for value in row[key])
                                for key in (
                                    "applicability_conditions",
                                    "exceptions",
                                    "normative_dependencies",
                                    "limitations",
                                    "required_parameters",
                                )
                            )
                            or type(row.get("page")) is not int
                            or row["page"] < 1
                            or row["requirement_id"] in seen
                            or row.get("document_id") != document_id
                            or row.get("source_sha256") != manifest["source_sha256"]
                            or not isinstance(row.get("normative_status"), dict)
                        ):
                            raise NormativeRequirementsUnavailable(
                                "ambiguous_atomic_requirement"
                            )
                        seen.add(row["requirement_id"])
                        raw = {
                            key: value
                            for key, value in row.items()
                            if key != "normative_status"
                        }
                        digest.update(
                            json.dumps(raw, ensure_ascii=False, sort_keys=True).encode(
                                "utf-8"
                            )
                        )
                        digest.update(b"\n")
                        rows.append(
                            {
                                **_map_text(row, intern_text),
                                "generation_id": generation_id,
                                "section_id": section_id,
                                "status_evidence": data.get("status_evidence", []),
                            }
                        )
                    next_offset = data.get("next_offset")
                    if next_offset is None:
                        break
                    if (
                        not batch
                        or type(next_offset) is not int
                        or next_offset != offset + len(batch)
                        or next_offset >= data["count"]
                    ):
                        raise NormativeRequirementsUnavailable(
                            "incomplete_atomic_pagination"
                        )
                    if offset == 0:
                        # До попадания в кеш всегда проверяются раздел, доступное поколение,
                        # дата оценки, свидетельства статуса и первая страница действующего API.
                        digest_id = (manifest.get("manifest") or {}).get(
                            "requirements_digest"
                        )
                        cache_key = (
                            hashlib.sha256(
                                json.dumps(
                                    [
                                        section_id,
                                        assessed_on,
                                        manifest,
                                        data.get("status_evidence_changed"),
                                        data.get("historical_source"),
                                        batch,
                                        data.get("next_offset"),
                                    ],
                                    sort_keys=True,
                                ).encode()
                            ).digest()
                            if digest_id and batch and data.get("next_offset")
                            else None
                        )
                        cached = self._versions.get(cache_key)
                        if cached is not None:
                            self._versions.move_to_end(cache_key)
                            await check_cancellation()
                            logging.getLogger(__name__).info(
                                "nfirst_cache action=hit generation=%s rows=%d",
                                generation_id,
                                data["count"],
                            )
                            return AtomicNormativeDocument(
                                _restore_snapshot(cached),
                                {**manifest, "assessed_on": assessed_on},
                            )
                    offset = next_offset
                if len(rows) != manifest["count"]:
                    raise NormativeRequirementsUnavailable(
                        "atomic_requirement_count_mismatch"
                    )
                source_manifest = manifest.get("manifest") or {}
                if (
                    source_manifest.get("requirements_digest")
                    and digest.hexdigest() != source_manifest["requirements_digest"]
                ):
                    raise NormativeRequirementsUnavailable(
                        "atomic_requirements_digest_mismatch"
                    )
                if cache_key is not None:
                    self._remember(cache_key, rows)
                return AtomicNormativeDocument(
                    tuple(rows), {**manifest, "assessed_on": assessed_on}
                )
        except (httpx.HTTPError, json.JSONDecodeError, UnicodeDecodeError) as error:
            raise NormativeRequirementsUnavailable(
                f"knowledge_atomic_read_failed:{type(error).__name__}"
            ) from error
