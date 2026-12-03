# services/api-gateway/src/pdrd_api_gateway/infrastructure/session_prompts.py

"""Каталог Analysis Service и временные правки в SQLite на tmpfs Gateway."""

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from time import time
from uuid import UUID

import httpx

from pdrd_api_gateway.domain.prompt_snapshot import digest


class PromptStateUnavailable(RuntimeError):
    """Каталог или временное хранилище сейчас недоступны."""


@dataclass(frozen=True, slots=True)
class SessionPrompts:
    """Работает между процессами Gateway без постоянного хранилища правок."""

    path: Path
    analysis_url: str

    async def prune(
        self,
        active_session_ids: Callable[[list[str]], Awaitable[set[str]]] | None = None,
    ) -> None:
        """Удаляет просроченные правки даже при отсутствии действий пользователя."""
        if not self.path.is_file():
            return
        await self.overrides(UUID(int=0), None)
        if active_session_ids is None:
            return
        try:
            owners = await asyncio.to_thread(self._stored_owners)
            for batch in batched(sorted(owners), 100):
                active = await active_session_ids(list(batch))
                expired = set().union(*(owners[owner] for owner in batch)) - active
                if expired:
                    await asyncio.to_thread(self._remove_sessions, expired)
        except (OSError, sqlite3.Error) as error:
            raise PromptStateUnavailable("Очистка промптов недоступна.") from error

    def _stored_owners(self) -> dict[str, set[str]]:
        """Читает только UUID для сверки статуса с Auth Service."""
        owners: dict[str, set[str]] = {}
        with closing(sqlite3.connect(self.path)) as db:
            for session, owner in db.execute(
                "SELECT session, owner FROM overrides WHERE owner IS NOT NULL"
            ):
                owners.setdefault(owner, set()).add(session)
        return owners

    def _remove_sessions(self, expired: set[str]) -> None:
        """Удаляет завершённые сессии без записи их текстов куда-либо ещё."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA secure_delete = ON")
            db.executemany(
                "DELETE FROM overrides WHERE session = ?", ((key,) for key in expired)
            )

    async def catalog(self) -> list[dict]:
        """Загружает собственные инструкции PDRD и сверяет базовые версии."""
        try:
            async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                response = await client.get(
                    f"{self.analysis_url.rstrip('/')}/internal/v1/prompt-catalog"
                )
            rows = response.raise_for_status().json()
            if (
                not isinstance(rows, list)
                or not rows
                or len(rows) != len({row["id"] for row in rows})
            ):
                raise ValueError("Пустой или неоднозначный каталог.")
            for row in rows:
                if row["version"] != digest(row["base_text"]):
                    raise ValueError("Некорректная версия каталога.")
            return rows
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            raise PromptStateUnavailable(
                "Каталог промптов временно недоступен."
            ) from error

    async def overrides(
        self,
        session_id: UUID,
        expires_at: float | None,
        updates: dict[str, str | None] | None = None,
        *,
        clear: bool = False,
        owner: UUID | None = None,
        clear_owner: bool = False,
    ) -> dict[str, str]:
        """Атомарно применяет только переданные изменения одной сессии."""
        try:
            return await asyncio.to_thread(
                self._update, session_id, expires_at, updates, clear, owner, clear_owner
            )
        except (OSError, sqlite3.Error) as error:
            raise PromptStateUnavailable("Временные промпты недоступны.") from error

    def _update(
        self, session_id, expires_at, updates, clear, owner, clear_owner
    ) -> dict[str, str]:
        """Сериализует чтение и изменение при запросах из разных вкладок."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS overrides "
                "(session TEXT PRIMARY KEY, expires REAL NOT NULL, texts TEXT NOT NULL, owner TEXT)"
            )
            now = time()
            db.execute("DELETE FROM overrides WHERE expires <= ?", (now,))
            if clear_owner and owner is not None:
                db.execute("DELETE FROM overrides WHERE owner = ?", (str(owner),))
            key = str(session_id)
            row = db.execute(
                "SELECT texts, owner FROM overrides WHERE session = ?", (key,)
            ).fetchone()
            texts = json.loads(row[0]) if row and not clear else {}
            if expires_at is None and not clear and updates is None:
                return texts
            for prompt_id, text in (updates or {}).items():
                if text is None:
                    texts.pop(prompt_id, None)
                else:
                    texts[prompt_id] = text
            if not texts or expires_at is None or expires_at <= now:
                db.execute("DELETE FROM overrides WHERE session = ?", (key,))
                return {}
            db.execute(
                "INSERT OR REPLACE INTO overrides VALUES (?, ?, ?, ?)",
                (
                    key,
                    expires_at,
                    json.dumps(texts, ensure_ascii=False),
                    str(owner) if owner else row[1] if row else None,
                ),
            )
            return texts
