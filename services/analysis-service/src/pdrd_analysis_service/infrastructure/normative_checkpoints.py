# services/analysis-service/src/pdrd_analysis_service/infrastructure/normative_checkpoints.py

"""Долговечные контрольные точки только завершённых страниц Check Norms."""

import asyncio
import logging
import os
import tempfile
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from time import time

logger = logging.getLogger(__name__)


class NormativeCheckpoints:
    """Хранит страницы в проектном томе по точному входу, версии и снимку."""

    def __init__(self, root: Path, ttl_seconds: int) -> None:
        """Использует том кэша и срок годности, заданные для Analysis Service."""
        self._root = root / "check-norms-pages"
        self._ttl = ttl_seconds
        self._next_prune = 0.0

    @staticmethod
    def key(*parts: str) -> str:
        """Фиксирует границы полей ключа для старых и новых артефактов."""
        return sha256("\0".join(("check-norms-page-v1", *parts)).encode()).hexdigest()

    async def load(self, key: str) -> str | None:
        """Не использует просроченные или недоступные контрольные точки."""
        try:
            return await asyncio.to_thread(self._read, key)
        except FileNotFoundError:
            return None
        except OSError:
            logger.warning("normative_checkpoint_read_unavailable key=%s", key[:12])
            return None

    def _read(self, key: str) -> str | None:
        path = self._root / f"{key}.json"
        if path.stat().st_mtime + self._ttl < time():
            return None
        return path.read_text(encoding="utf-8")

    async def save(self, key: str, payload: str) -> None:
        """Атомарно сохраняет готовую страницу и её доказательства для следующего вызова."""
        now = time()
        prune = now >= self._next_prune
        if prune:
            self._next_prune = now + 3600
        try:
            await asyncio.to_thread(self._write, key, payload, now, prune)
        except OSError:
            logger.warning("normative_checkpoint_write_unavailable key=%s", key[:12])

    def _write(self, key: str, payload: str, now: float, prune: bool) -> None:
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self._root / f"{key}.json"
        fd, name = tempfile.mkstemp(dir=self._root, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(name, target)
        finally:
            with suppress(FileNotFoundError):
                Path(name).unlink()
        if prune:
            for path in self._root.glob("*.json"):
                with suppress(OSError):
                    if path.stat().st_mtime + self._ttl < now:
                        path.unlink()
