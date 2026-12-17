# services/equipment-search-service/src/pdrd_equipment_search_service/infrastructure/safe_download.py

"""Безопасная загрузка внешней документации с закреплением проверенного IP."""

import asyncio
import http.client
import ipaddress
import socket
import ssl
from dataclasses import dataclass, field
from threading import Event
from urllib.parse import urljoin, urlsplit

from pdrd_equipment_search_service.domain.diagnostics import (
    DocumentOperationError,
    ReasonCode,
)
from pdrd_equipment_search_service.domain.equipment import DownloadedDocument
from pdrd_equipment_search_service.infrastructure.active_requests import ActiveRequests


class UnsafeDocumentUrlError(DocumentOperationError):
    """URL ведёт во внутреннюю сеть или нарушает политику источника."""

    default_code = ReasonCode.URL_BLOCKED


class InvalidDocumentResponseError(DocumentOperationError):
    """Ответ не является допустимым PDF/HTML документом."""

    default_code = ReasonCode.UNSUPPORTED_FILE


class _PinnedHttpConnection(http.client.HTTPConnection):
    """Подключается только к уже проверенному IP, сохраняя исходный Host."""

    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        """Сохраняет проверенный адрес для TCP подключения."""
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        """Открывает TCP-соединение к закреплённому публичному IP."""
        self.sock = socket.create_connection(
            (self._address, self.port),
            self.timeout,
        )


class _PinnedHttpsConnection(http.client.HTTPSConnection):
    """Проверяет TLS исходного hostname при подключении к закреплённому IP."""

    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        """Создаёт стандартный проверяющий TLS-контекст."""
        super().__init__(
            host,
            port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        self._address = address

    def connect(self) -> None:
        """Подключается к закреплённому IP с проверкой сертификата hostname."""
        raw = socket.create_connection((self._address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def _public_address(hostname: str, port: int) -> str:
    """Отклоняет адрес, если любой DNS-ответ не является публичным."""
    try:
        answers = socket.getaddrinfo(
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except OSError as error:
        raise UnsafeDocumentUrlError(
            "Не удалось проверить DNS источника.", code=ReasonCode.DNS_ERROR
        ) from error
    addresses = tuple(dict.fromkeys(row[4][0] for row in answers))
    if not addresses or any(
        not ipaddress.ip_address(address).is_global for address in addresses
    ):
        raise UnsafeDocumentUrlError("Источник указывает на непубличный IP.")
    return addresses[0]


def _target(url: str, *, allow_http: bool) -> tuple[str, str, int, str]:
    """Проверяет схему, credentials, порт и DNS перед запросом."""
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as error:
        raise UnsafeDocumentUrlError("Некорректный URL документа.") from error
    if (
        parsed.scheme not in {"https", "http"}
        or (parsed.scheme == "http" and not allow_http)
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or not 1 <= port <= 65535
    ):
        raise UnsafeDocumentUrlError("Недопустимый URL документа.")
    address = _public_address(hostname, port)
    path = parsed.path or "/"
    if parsed.query:
        path += f"?{parsed.query}"
    return hostname, address, port, path


@dataclass(frozen=True, slots=True)
class SafeDocumentDownloader:
    """Загружает PDF/HTML с лимитом байтов и контролем каждого redirect."""

    max_bytes: int = 12_000_000
    max_redirects: int = 4
    timeout_seconds: float = 10.0
    _active: ActiveRequests = field(
        default_factory=ActiveRequests, init=False, repr=False, compare=False
    )
    _hosts: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    async def download(
        self,
        url: str,
        *,
        allow_http: bool = False,
        allowed_redirect_hosts: tuple[str, ...] = (),
    ) -> DownloadedDocument:
        """Совмещает только загрузки с идентичными разрешениями на сеть и переходы."""
        key = (url, allow_http, tuple(sorted(allowed_redirect_hosts)))
        return await self._active.run(
            key, lambda: self._limited(url, allow_http, allowed_redirect_hosts)
        )

    async def _limited(self, url, allow_http, allowed_redirect_hosts):
        """Не отправляет более двух одновременных загрузок к исходному хосту."""
        try:
            host = urlsplit(url).hostname
        except ValueError as error:
            raise UnsafeDocumentUrlError("Недопустимый адрес документа.") from error
        lock, count = self._hosts.get(host, (asyncio.Semaphore(2), 0))
        self._hosts[host] = (lock, count + 1)
        try:
            async with lock:
                return await self._fetch(url, allow_http, allowed_redirect_hosts)
        finally:
            count = self._hosts[host][1] - 1
            if count:
                self._hosts[host] = (lock, count)
            else:
                self._hosts.pop(host)

    async def _fetch(self, url, allow_http, allowed_redirect_hosts):
        """Запускает блокирующий сетевой код вне event loop."""
        cancel_event = Event()
        try:
            return await asyncio.to_thread(
                self._download_sync,
                url,
                allow_http=allow_http,
                cancel_event=cancel_event,
                allowed_redirect_hosts=allowed_redirect_hosts,
            )
        except ssl.SSLError as error:
            raise DocumentOperationError(
                "Ошибка проверки TLS источника.", code=ReasonCode.TLS_ERROR
            ) from error
        except TimeoutError as error:
            raise DocumentOperationError(
                "Превышено время загрузки.", code=ReasonCode.TIMEOUT
            ) from error
        except (OSError, http.client.HTTPException) as error:
            raise DocumentOperationError(
                "Сетевая ошибка загрузки.", code=ReasonCode.NETWORK_ERROR
            ) from error
        finally:
            cancel_event.set()

    def _download_sync(
        self,
        url: str,
        *,
        allow_http: bool,
        cancel_event: Event | None = None,
        allowed_redirect_hosts: tuple[str, ...] = (),
    ) -> DownloadedDocument:
        """Проверяет каждый переход, закрепляет IP и читает ограниченное тело."""
        original_host = urlsplit(url).hostname
        current = url
        for redirect in range(self.max_redirects + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise InvalidDocumentResponseError("Загрузка отменена.")
            hostname, address, port, path = _target(
                current,
                allow_http=allow_http,
            )
            if hostname != original_host and (
                hostname not in allowed_redirect_hosts
                or urlsplit(current).scheme != "https"
            ):
                raise UnsafeDocumentUrlError(
                    "Redirect на другой hostname требует отдельного разрешения.",
                    code=ReasonCode.REDIRECT_BLOCKED,
                )
            connection_class = (
                _PinnedHttpsConnection
                if urlsplit(current).scheme == "https"
                else _PinnedHttpConnection
            )
            connection = connection_class(
                hostname,
                port,
                address,
                self.timeout_seconds,
            )
            try:
                connection.request(
                    "GET",
                    path,
                    headers={
                        "Accept": "application/pdf,text/html",
                        "User-Agent": "PDRD-Equipment-Search/1.0",
                    },
                )
                response = connection.getresponse()
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location or redirect >= self.max_redirects:
                        raise InvalidDocumentResponseError(
                            "Недопустимая цепочка redirect.",
                            code=ReasonCode.REDIRECT_BLOCKED,
                        )
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    raise InvalidDocumentResponseError(
                        f"Источник вернул HTTP {response.status}.",
                        code=ReasonCode.HTTP_ERROR,
                    )
                declared = response.getheader("Content-Length")
                if declared and int(declared) > self.max_bytes:
                    raise InvalidDocumentResponseError(
                        "Документ превышает допустимый размер.",
                        code=ReasonCode.FILE_TOO_LARGE,
                    )
                chunks: list[bytes] = []
                total = 0
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InvalidDocumentResponseError("Загрузка отменена.")
                    chunk = response.read(min(65536, self.max_bytes - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise InvalidDocumentResponseError(
                            "Документ превышает допустимый размер.",
                            code=ReasonCode.FILE_TOO_LARGE,
                        )
                    chunks.append(chunk)
                content = b"".join(chunks)
                media_type = _detect_media_type(content)
                return DownloadedDocument(content, current, media_type)
            finally:
                connection.close()
        raise InvalidDocumentResponseError("Слишком много redirect.")


def _detect_media_type(content: bytes) -> str:
    """Определяет фактический формат, игнорируя Content-Type сервера."""
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    prefix = content[:2048].lstrip().lower()
    if prefix.startswith(b"<!doctype html") or prefix.startswith(b"<html"):
        return "text/html"
    raise InvalidDocumentResponseError("Ответ не является PDF или HTML документом.")
