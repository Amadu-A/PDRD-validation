# services/knowledge-service/src/pdrd_knowledge_service/domain/normative_references.py

"""Адресный поиск только по совместно указанным редакции и номеру пункта."""

import re
from collections import defaultdict

from pdrd_knowledge_service.domain.search import VectorPoint

_CODE = (
    r"(?P<code>(?:СП|ГОСТ(?:\s+Р)?|СНиП)\s+\d+(?:[.\-–]\d+)*[.\-–]\d{4})(?![\w-]|\.\d)"
)
_CLAUSE = r"(?:п(?:ункт(?:а|у|ом|е)?)?\.?)\s*(?P<clause>(?:\d+|[А-ЯA-Z])(?:\.\d+)+)(?!\w|\.\d)"
_SEP = r"[\s,:;()–-]+"
_REFERENCES = tuple(
    re.compile(r"\b" + pattern, re.I)
    for pattern in (_CODE + _SEP + _CLAUSE, _CLAUSE + _SEP + _CODE)
)


def explicit_references(query: str) -> tuple[tuple[str, str], ...]:
    """Не угадывает документ по одному номеру пункта или году из соседней строки."""
    pairs = []
    for pattern in _REFERENCES:
        for match in pattern.finditer(query):
            code = " ".join(match["code"].upper().replace("–", "-").split())
            pairs.append((match.start(), (code, match["clause"].upper())))
    return tuple(dict.fromkeys(pair for _, pair in sorted(pairs)))


def topic_words(query: str) -> str:
    """Выделяет предмет проверки из пакета finding, не меняя запрос к векторам и ответ клиенту."""
    lines = query.strip().splitlines()
    if len(lines) > 1 and lines[0].startswith("Найти применимое требование"):
        query = lines[-1].strip()
    query = re.sub(r"\bчисло(?=\s+\w+)", "количество", query, flags=re.I)
    return re.sub(r"\bугольн\w*\s+(склад\w*)", r"\1 угля", query, flags=re.I)


def clause_candidates(rows: list[dict], section_id: str):
    """Точное совпадение адреса даёт кандидата без оценки сходства и без вывода о применимости."""
    grouped = defaultdict(list)
    for row in rows:
        key = (row["document_code"], row["clause"])
        if row.get("edition") != key[0][-4:]:
            continue
        grouped[key].append(
            VectorPoint(
                point_id=row["point_id"],
                score=0.0,
                payload={
                    "section_id": section_id,
                    "document_id": row["document_id"],
                    "source_file": row["source_file"],
                    "source_sha256": row["source_sha256"],
                    "page": row["page"],
                    "text": row["source_text"],
                    # Результат поиска не подтверждает ни статус, ни применимость.
                    "atomic_requirement": {
                        name: row[name]
                        for name in (
                            "requirement_id",
                            "point_id",
                            "document_id",
                            "document_code",
                            "source_sha256",
                            "edition",
                            "clause",
                            "subclause",
                            "page",
                            "generation_id",
                        )
                        if row.get(name) is not None
                    },
                },
            )
        )
    return grouped
