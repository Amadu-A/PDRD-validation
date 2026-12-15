# services/equipment-search-service/src/pdrd_equipment_search_service/infrastructure/active_requests.py

"""Совместное ожидание одинаковых публичных запросов в одном процессе EQ."""

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")


@dataclass(slots=True)
class _Pending:
    """Сетевое обращение без проекта, пользовательской сессии и результата сравнения."""

    task: asyncio.Task
    clients: int = 0


@dataclass(slots=True)
class ActiveRequests:
    """Действует в одном цикле событий. Не кеширует ответы или ошибки между вызовами."""

    _pending: dict[Hashable, _Pending] = field(default_factory=dict, repr=False)

    async def run(self, key: Hashable, send: Callable[[], Awaitable[T]]) -> T:
        """Отмена последнего подписчика прекращает общую операцию."""
        pending = self._pending.get(key)
        if pending is None or pending.task.done():
            pending = _Pending(asyncio.create_task(send()))
            self._pending[key] = pending
        pending.clients += 1
        try:
            return await asyncio.shield(pending.task)
        finally:
            pending.clients -= 1
            if not pending.clients:
                if self._pending.get(key) is pending:
                    self._pending.pop(key)
                if not pending.task.done():
                    pending.task.cancel()
