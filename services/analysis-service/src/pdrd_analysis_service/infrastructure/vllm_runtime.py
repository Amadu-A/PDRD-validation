# services/analysis-service/src/pdrd_analysis_service/infrastructure/vllm_runtime.py

"""Фактические возможности и версия inference API за логическим именем модели."""

import asyncio
import json
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from math import ceil
from time import monotonic

import httpx
from PIL import Image


@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    """Окно модели и ключ кэша для опознанного runtime."""

    physical_model: str | None = None
    context_limit: int | None = None
    identity: str | None = None


class VllmRuntime:
    """Обновляет метаданные совместно для readiness, токенизации и кэшей."""

    def __init__(
        self,
        base_url: str,
        alias: str,
        namespace: str,
        timeout: float,
        *,
        request_profile: str = "",
    ) -> None:
        """Связывает обнаруженные возможности с конфигурацией запросов PDRD."""
        self.base_url = base_url.rstrip("/")
        self.server_url = self.base_url.removesuffix("/v1")
        self.alias = alias
        self.namespace = namespace
        self.request_profile = request_profile
        self.timeout = timeout
        self._profile = RuntimeProfile()
        self._expires = 0.0
        self._lock = asyncio.Lock()
        self._unsupported_tokenize_until = 0.0

    async def profile(self) -> RuntimeProfile:
        """При отказе метаданных обходит кэш, избегая выдачи ответа прежней модели."""
        async with self._lock:
            if monotonic() < self._expires:
                return self._profile
            profile = RuntimeProfile()
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout, trust_env=False
                ) as client:
                    response = await client.get(f"{self.base_url}/models")
                    rows = response.raise_for_status().json()["data"]
                    row = next(item for item in rows if item.get("id") == self.alias)
                    try:
                        version = (
                            (await client.get(f"{self.server_url}/version"))
                            .raise_for_status()
                            .json()
                            .get("version")
                        )
                    except (httpx.HTTPError, ValueError, AttributeError):
                        version = None
                root = row.get("root")
                physical = (
                    root
                    if isinstance(root, str) and root and root != self.alias
                    else None
                )
                limit = row.get("max_model_len")
                context = limit if type(limit) is int and limit > 0 else None
                metadata = [
                    self.base_url,
                    self.alias,
                    physical,
                    row.get("revision"),
                    version,
                    context,
                    self.namespace,
                    self.request_profile,
                ]
                identity = (
                    sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest()
                    if physical or self.namespace
                    else None
                )
                profile = RuntimeProfile(physical, context, identity)
            except (
                httpx.HTTPError,
                StopIteration,
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
            ):
                pass
            changed = self._profile.identity != profile.identity
            if changed:
                self._unsupported_tokenize_until = 0.0
            self._profile = profile
            self._expires = monotonic() + (
                30 if profile.context_limit or profile.identity else 5
            )
            return profile

    async def cache_identity(self) -> str | None:
        """Возвращает fingerprint без пользовательских данных и credential."""
        return (await self.profile()).identity

    async def tokenize(self, payload: dict) -> int | None:
        """Считает настоящий вход, включая шаблон и изображение, если API доступен."""
        if monotonic() < self._unsupported_tokenize_until:
            return None
        request = {
            key: payload[key]
            for key in ("model", "messages", "chat_template_kwargs")
            if key in payload
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, trust_env=False
            ) as client:
                response = await client.post(
                    f"{self.server_url}/tokenize", json=request
                )
                if response.status_code in {404, 405, 501}:
                    self._unsupported_tokenize_until = monotonic() + 30
                count = response.raise_for_status().json()["count"]
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return None
        return count if type(count) is int and count >= 0 else None


def conservative_input_tokens(prompt: str, image: bytes | None) -> int:
    """Оценивает вход без токенизатора, резервируя место для шаблона и изображения."""
    visual = 0
    if image:
        try:
            with Image.open(BytesIO(image)) as opened:
                visual = max(4096, ceil(opened.width / 14) * ceil(opened.height / 14))
        except (OSError, ValueError, Image.DecompressionBombError):
            visual = 16384
    return len(prompt.encode("utf-8")) + visual + 512
