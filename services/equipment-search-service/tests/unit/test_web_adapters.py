# services/equipment-search-service/tests/unit/test_web_adapters.py

"""Проверки JSON поиска и запрета SSRF при загрузке документации."""

import socket

import httpx
import pytest
from pdrd_equipment_search_service.infrastructure import safe_download
from pdrd_equipment_search_service.infrastructure.searxng import SearxngSearch


async def test_shared_search_readiness_does_not_query_external_engines():
    """Readiness подтверждает Docker DNS/HTTP и не тратит внешние поисковые запросы."""
    paths = []

    def handler(request):
        """Возвращает только стартовую страницу общего сервиса."""
        paths.append(request.url.path)
        return httpx.Response(200, text="SearXNG")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await SearxngSearch(client, "http://searxng:8080").is_ready()
    assert paths == ["/"]


async def test_failed_search_engines_are_not_reported_as_missing_documents():
    """Пустая выдача при отказе движков не равна успешному поиску без результатов."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"results": [], "unresponsive_engines": [["bing", "timeout"]]}
            )
        )
    ) as client:
        with pytest.raises(ValueError, match="недоступны"):
            await SearxngSearch(client, "http://searxng:8080").search("DRC-100B", 5)


@pytest.mark.asyncio
async def test_searxng_parses_only_valid_unique_urls() -> None:
    """Snippet не используется; повторные и внутренние ссылки исключаются."""
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://maker.example/manual.pdf",
                        "title": "Manual",
                        "content": "Не доказательство",
                    },
                    {"url": "https://maker.example/manual.pdf", "title": "Duplicate"},
                    {"url": "file:///etc/passwd", "title": "Bad"},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await SearxngSearch(client, "http://searxng:8080").search(
            "MEAN WELL DRC-100B datasheet",
            5,
        )
    assert len(hits) == 1
    assert hits[0].url == "https://maker.example/manual.pdf"
    assert requests[0].url.params["format"] == "json"
    assert requests[0].url.params["q"] == "MEAN WELL DRC-100B datasheet"


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "169.254.169.254",
        "192.168.1.1",
        "::1",
        "fc00::1",
    ],
)
def test_private_dns_answers_are_rejected(monkeypatch, address: str) -> None:
    """Любой внутренний DNS-ответ запрещает запрос до подключения."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 443))
        ],
    )
    with pytest.raises(safe_download.UnsafeDocumentUrlError):
        safe_download._target("https://maker.example/manual.pdf", allow_http=False)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://maker.example/manual.pdf",
        "https://user:pass@maker.example/manual.pdf",
        "https://maker.example:99999/manual.pdf",
    ],
)
def test_unsafe_url_is_rejected_before_network(monkeypatch, url: str) -> None:
    """Схема, credentials и порт проверяются до DNS запроса."""
    monkeypatch.setattr(
        safe_download,
        "_public_address",
        lambda host, port: "8.8.8.8",
    )
    with pytest.raises(safe_download.UnsafeDocumentUrlError):
        safe_download._target(url, allow_http=False)


def test_actual_media_type_ignores_server_label() -> None:
    """Загрузчик принимает только настоящий PDF или HTML."""
    assert safe_download._detect_media_type(b"%PDF-1.7") == "application/pdf"
    assert safe_download._detect_media_type(b"<!DOCTYPE html><html>") == "text/html"
    with pytest.raises(safe_download.InvalidDocumentResponseError):
        safe_download._detect_media_type(b"not a document")


def test_cancelled_download_stops_before_dns(monkeypatch) -> None:
    """Отменённый поток не запускает DNS и следующий HTTP запрос."""
    from threading import Event

    cancelled = Event()
    cancelled.set()

    def unexpected(*args, **kwargs):
        """Любое разрешение адреса после отмены является ошибкой."""
        raise AssertionError("DNS после отмены")

    monkeypatch.setattr(safe_download, "_target", unexpected)
    with pytest.raises(safe_download.InvalidDocumentResponseError, match="отменена"):
        safe_download.SafeDocumentDownloader()._download_sync(
            "https://maker.example/manual.pdf", allow_http=False, cancel_event=cancelled
        )


def test_mixed_public_and_private_dns_answers_are_rejected(monkeypatch) -> None:
    """Публичный первый адрес не скрывает внутренний второй DNS ответ."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.1", 443)),
        ],
    )
    with pytest.raises(safe_download.UnsafeDocumentUrlError):
        safe_download._target("https://maker.example/manual.pdf", allow_http=False)


async def test_same_public_search_shared_only_while_active_and_not_cancelled_by_peer():
    """Два задания разделяют только сетевую выдачу. Отмена одного не касается другого."""
    import asyncio

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def respond(request):
        calls.append(request)
        entered.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "results": [{"url": "https://example.test/a.pdf", "title": "Паспорт"}]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        web = SearxngSearch(client, "http://searxng:8080")
        first = asyncio.create_task(web.search("DRC-100B", 3))
        second = asyncio.create_task(web.search("DRC-100B", 3))
        await asyncio.wait_for(entered.wait(), timeout=3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert len(await second) == 1
        assert len(calls) == 1
        assert len(await web.search("DRC-100B", 3)) == 1 and len(calls) == 2


async def test_downloader_isolates_redirect_policies_and_bounds_parallel_host(
    monkeypatch,
):
    """Один URL под разными политиками проверяется отдельно. Очередь хоста ограничена."""
    import asyncio

    active = peak = 0
    calls = []

    async def fake(self, url, allow_http, allowed_redirect_hosts):
        nonlocal active, peak
        calls.append((url, allowed_redirect_hosts))
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0.01)
        active -= 1
        return url

    monkeypatch.setattr(safe_download.SafeDocumentDownloader, "_fetch", fake)
    client = safe_download.SafeDocumentDownloader()
    url = "https://example.test/doc"
    results = await asyncio.gather(
        client.download(url),
        client.download(url),
        client.download(url, allowed_redirect_hosts=("cdn.example.test",)),
        client.download(url + "2"),
    )
    assert results == [url, url, url, url + "2"] and len(calls) == 3
    assert peak == 2 and not client._hosts
