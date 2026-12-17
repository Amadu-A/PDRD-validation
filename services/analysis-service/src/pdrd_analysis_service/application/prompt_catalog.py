# services/analysis-service/src/pdrd_analysis_service/application/prompt_catalog.py

"""Каталог инструкций и локальная привязка неизменяемого снимка к запросу."""

import json
import re
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from types import MappingProxyType

from pdrd_analysis_service.application.prompt_resources import PROMPTS

_FIELDS = re.compile(r"\{\{([a-z0-9_]+)\}\}")
_snapshot: ContextVar[Mapping[str, str] | None] = ContextVar(
    "prompt_snapshot", default=None
)
_snapshot_digest: ContextVar[str | None] = ContextVar(
    "prompt_snapshot_digest", default=None
)
_GROUPS = {
    "system": "Служебные инструкции",
    "normative": "Нормативная проверка",
    "technical_assignment": "Техническое задание",
    "equipment": "Оборудование",
    "specification": "Извлечение данных",
    "finalization": "Финализация",
    "understanding": "Извлечение данных",
    "graphics": "Графика",
    "document": "Контекст проекта",
    "project_context": "Контекст проекта",
}


def base_text(prompt_id: str) -> str:
    """Возвращает точный текст из исходного каталога."""
    return PROMPTS[prompt_id][1]


def has_prompt_snapshot() -> bool:
    """Отличает новое задание от прежнего вызова без снимка."""
    return _snapshot.get() is not None


def catalog() -> list[dict]:
    """Описывает доступные инструкции и структуру без входных данных задания."""
    return [
        {
            "id": key,
            "title": title,
            "group": _GROUPS[key.split(".")[0]],
            "service": "Analysis Service",
            "version": sha256(text.encode()).hexdigest(),
            "base_text": text,
            "fields": list(dict.fromkeys(_FIELDS.findall(text))),
        }
        for key, (title, text) in PROMPTS.items()
    ]


@contextmanager
def use_prompt_snapshot(texts: Mapping[str, str], *, digest: str | None = None):
    """Изолирует одновременные задания и наследуется задачами одного запроса."""
    copied = dict(texts)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        digest = sha256(
            json.dumps(copied, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
    token = _snapshot.set(MappingProxyType(copied))
    digest_token = _snapshot_digest.set(digest)
    try:
        yield
    finally:
        _snapshot_digest.reset(digest_token)
        _snapshot.reset(token)


def prompt_snapshot_digest() -> str | None:
    """Возвращает версию снимка для диагностики и точного кэша."""
    return _snapshot_digest.get()


def instruction_available(prompt_id: str) -> bool:
    """Старое задание не должно получить текст, отсутствующий в его снимке."""
    current = _snapshot.get()
    return prompt_id in (PROMPTS if current is None else current)


def instruction(prompt_id: str, **values: object) -> str:
    """Подставляет данные буквально. Удалённые поля передаются отдельным блоком."""
    current = _snapshot.get()
    template = base_text(prompt_id) if current is None else current[prompt_id]
    if not values:
        return template
    fields = set(_FIELDS.findall(template))
    rendered = _FIELDS.sub(
        lambda match: str(values[match[1]]) if match[1] in values else match[0],
        template,
    )
    omitted = [
        f"{key}:\n{value}"
        for key, value in values.items()
        if key not in fields and value != ""
    ]
    if omitted:
        rendered += "\n\n--- ДАННЫЕ ЗАДАНИЯ ---\n" + "\n\n".join(omitted)
    return rendered
