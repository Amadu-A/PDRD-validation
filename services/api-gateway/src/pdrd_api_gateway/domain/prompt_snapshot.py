# services/api-gateway/src/pdrd_api_gateway/domain/prompt_snapshot.py

"""Неизменяемый снимок инструкций и контроль целостности."""

import json
from hashlib import sha256


def digest(text: str) -> str:
    """Возвращает версию точного текста."""
    return sha256(text.encode()).hexdigest()


def freeze_prompts(catalog: list[dict], overrides: dict[str, str]) -> str:
    """Фиксирует базовые версии и действующие тексты одной заявки."""
    entries = {
        row["id"]: {
            "service": row["service"],
            "base_version": row["version"],
            "text": overrides.get(row["id"], row["base_text"]),
        }
        for row in catalog
    }
    for row in entries.values():
        row["version"] = digest(row["text"])
    body = json.dumps(
        entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return json.dumps(
        {"schema": 1, "digest": digest(body), "entries": body}, ensure_ascii=False
    )


def read_snapshot(snapshot: str) -> dict:
    """Проверяет digest перед выдачей или использованием сохраненного снимка."""
    data = json.loads(snapshot)
    body = data["entries"]
    if data["schema"] != 1 or data["digest"] != digest(body):
        raise ValueError("Нарушена целостность снимка промптов.")
    return {"schema": 1, "digest": data["digest"], "entries": json.loads(body)}


def project_context_prompt_version(snapshot: str | None, runtime_identity: str) -> str:
    """Разделяет результаты классификации ПЗ по текстам и inference runtime."""
    if snapshot is None:
        return digest(f"legacy:{runtime_identity}")
    entries = read_snapshot(snapshot)["entries"]
    return digest(
        entries["project_context.validate"]["version"]
        + entries["system.retry"]["version"]
        + runtime_identity
    )
