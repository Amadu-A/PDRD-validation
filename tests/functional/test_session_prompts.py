# tests/functional/test_session_prompts.py

"""Сессионные правки на настоящих маршрутах Gateway, снимок и отправка VLM."""

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from pdrd_analysis_service.application.prompt_catalog import (
    catalog,
    instruction,
    use_prompt_snapshot,
)
from pdrd_analysis_service.application.understanding_contract import (
    build_understanding_contract,
)
from pdrd_analysis_service.infrastructure.vllm import VllmStructuredVisionModel
from pdrd_api_gateway.application.use_cases.create_analysis_job import CreateAnalysisJob
from pdrd_api_gateway.application.use_cases.get_analysis_job import GetAnalysisJob
from pdrd_api_gateway.application.use_cases.submit_analysis import SubmitAnalysis
from pdrd_api_gateway.core.container import build_container
from pdrd_api_gateway.domain.analysis_submission import AnalysisSubmission
from pdrd_api_gateway.domain.prompt_snapshot import freeze_prompts, read_snapshot
from pdrd_api_gateway.infrastructure import session_prompts
from pdrd_api_gateway.infrastructure.orchestration.n8n import N8nAnalysisOrchestrator
from pdrd_api_gateway.infrastructure.storage.filesystem import (
    LocalFilesystemAnalysisArtifactStore,
)
from pdrd_api_gateway.main import create_app

PREFIX = "/api/v1/session/prompts"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    """Подменяет Auth HTTP и каталог, сохраняя настоящий tmpfs-адаптер и ACL."""
    base = build_container()
    origin = "http://testserver"
    proxy = base.settings.identity_proxy.model_copy(
        update={
            "authorization_enabled": True,
            "enabled": False,
            "public_origin": origin,
        }
    )
    path = tmp_path / "sessions.sqlite3"
    cfg = base.settings.model_copy(
        update={"identity_proxy": proxy, "session_prompts_path": path}
    )
    store = LocalFilesystemAnalysisArtifactStore(root_path=tmp_path / "artifacts")
    jobs = {}

    async def add(job):
        """Сохраняет метаданные задания в тестовом хранилище."""
        jobs[job.id] = job

    @asynccontextmanager
    async def transaction():
        """Оставляет POST анализа и сборку снимка настоящими, не публикуя задания в RabbitMQ."""
        yield SimpleNamespace(
            analysis_jobs=SimpleNamespace(add=add, get=AsyncMock(side_effect=jobs.get)),
            outbox=SimpleNamespace(add=AsyncMock()),
            commit=AsyncMock(),
        )

    app = create_app(
        replace(
            base,
            settings=cfg,
            artifact_store=store,
            submit_analysis=SubmitAnalysis(store, CreateAnalysisJob(transaction)),
            get_analysis_job=GetAnalysisJob(transaction),
        )
    )
    sessions = {name: uuid4() for name in ("first", "second")}
    user = uuid4()  # Две сессии даже одного пользователя имеют разные правки.

    def introspect(request):
        """Возвращает права действующей тестовой сессии без рабочей роли."""
        if request.url.path.endswith("/active-session-ids"):
            assert json.loads(request.content) == [str(user)]
            return httpx.Response(200, json=[str(value) for value in sessions.values()])
        name = json.loads(request.content)["token"]
        if name not in sessions:
            return httpx.Response(401)
        return httpx.Response(
            200,
            json={
                "user_id": str(user),
                "permissions": [],
                "session_id": str(sessions[name]),
                "session_expires_at": time() + 300,
                "csrf_token": f"csrf-{name}",
            },
        )

    app.state.identity_authorizer._client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(introspect)
    )

    def source(request):
        """Разрешает только каталог Analysis Service для редактора и запуска заданий."""
        assert str(request.url) == (
            cfg.analysis_service.base_url.rstrip("/") + "/internal/v1/prompt-catalog"
        )
        return httpx.Response(200, json=catalog())

    monkeypatch.setattr(
        session_prompts,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **options: httpx.AsyncClient(
                transport=httpx.MockTransport(source), **options
            ),
            HTTPError=httpx.HTTPError,
        ),
    )
    return app, sessions, store


def test_real_routes_isolate_sessions_and_validate_csrf(runtime):
    """Гость и отозванная сессия закрыты, исходный текст восстанавливается буквально."""
    app, sessions, _ = runtime
    with TestClient(app) as client:
        assert client.get(PREFIX).status_code == 401
        client.cookies.set("pdrd_session", "first")
        baseline = client.get(PREFIX).json()["prompts"]
        assert {row["id"] for row in baseline} == {row["id"] for row in catalog()}
        updates = {
            "overrides": {
                "understanding.page": "FIRST",
                "finalization.findings": "FINAL",
            }
        }
        assert client.put(PREFIX, json=updates).status_code == 403
        headers = {"Origin": "http://testserver", "X-CSRF-Token": "csrf-first"}
        assert (
            client.put(
                PREFIX,
                json={"overrides": {"spec.task": "Изменить Spec"}},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.put(
                PREFIX,
                json={"session_id": str(sessions["second"]), **updates},
                headers=headers,
            ).status_code
            == 422
        )
        assert client.put(PREFIX, json=updates, headers=headers).status_code == 200
        client.cookies.set("pdrd_session", "second")
        assert client.get(PREFIX).json()["prompts"] == baseline
        client.cookies.set("pdrd_session", "first")
        restored = client.delete(
            PREFIX + "/understanding.page/override", headers=headers
        ).json()
        rows = {row["id"]: row for row in restored["prompts"]}
        assert (
            rows["understanding.page"]["text"]
            == rows["understanding.page"]["base_text"]
        )
        assert rows["finalization.findings"]["text"] == "FINAL"
        sessions.pop("first")
        assert client.get(PREFIX).status_code == 401


async def test_prune_removes_revoked_and_expired_sessions(runtime):
    """Проверка Auth удаляет правки после завершения сессии без действий в редакторе."""
    app, sessions, _ = runtime
    prompts = app.state.session_prompts
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for name in ("first", "second"):
            client.cookies.set("pdrd_session", name)
            response = await client.put(
                PREFIX,
                headers={"Origin": "http://testserver", "X-CSRF-Token": f"csrf-{name}"},
                json={"overrides": {"understanding.page": name}},
            )
            assert response.status_code == 200
    expired = sessions.pop("first")
    await prompts.prune(app.state.identity_authorizer.active_session_ids)
    assert await prompts.overrides(expired, None) == {}
    assert await prompts.overrides(sessions["second"], None) == {
        "understanding.page": "second"
    }


async def test_persisted_snapshot_survives_session_changes_and_rejects_wrong_capability(
    runtime,
):
    """Снимок заморожен до обработки и читается по ссылке, закреплённой за документом."""
    app, sessions, store = runtime
    service = app.state.session_prompts
    edits = await service.overrides(
        sessions["first"], time() + 30, {"normative.check": "FIRST"}
    )
    snapshot = freeze_prompts(catalog(), edits)
    submission = replace(
        AnalysisSubmission.create(
            pdf_present=True,
            cad_present=False,
            pages=None,
            pdf_file_name="page.pdf",
            cad_file_name=None,
        ),
        prompt_snapshot=snapshot,
        prompt_token="a" * 64,
    )
    await store.save_request(
        submission=submission, pdf_content=b"sample", cad_content=None
    )
    await service.overrides(
        sessions["first"], time() + 30, {"normative.check": "SECOND"}
    )
    await service.overrides(sessions["first"], None, clear=True)
    artifact = await store.load_request(document_id=submission.document_id)
    assert (
        read_snapshot(artifact.submission.prompt_snapshot)["entries"][
            "normative.check"
        ]["text"]
        == "FIRST"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        url = f"/internal/v1/prompt-snapshots/{submission.document_id}"
        assert (
            await client.get(url, headers={"X-PDRD-Prompt-Token": "b" * 64})
        ).status_code == 404
        assert (
            await client.get(url, headers={"X-PDRD-Prompt-Token": "a" * 64})
        ).json()["texts"]["normative.check"] == "FIRST"


async def test_analysis_submission_freezes_session_input_before_orchestration(runtime):
    """Реальный POST закрепляет тексты и передаёт в workflow только версию и ссылку."""
    app, _, store = runtime
    identifier = "understanding.page"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.cookies.set("pdrd_session", "first")
        headers = {"Origin": "http://testserver", "X-CSRF-Token": "csrf-first"}
        first = await client.put(
            PREFIX, json={"overrides": {identifier: "FIRST"}}, headers=headers
        )
        assert first.status_code == 200
        frozen = await client.post(
            "/api/v1/analyses",
            files={"pdf": ("sample.pdf", b"pdf", "application/pdf")},
            data={"use_equipment_web_search": "true"},
            headers=headers,
        )
        assert frozen.status_code == 202, frozen.text
        job_id = UUID(frozen.json()["job_id"])
        job = await app.state.container.get_analysis_job.execute(job_id=job_id)
        snapshot_url = f"/api/v1/analyses/{job_id}/prompt-snapshot"
        snapshot = (await client.get(snapshot_url)).raise_for_status().json()
        assert snapshot["entries"][identifier]["text"] == "FIRST"
        changed = await client.put(
            PREFIX, json={"overrides": {identifier: "SECOND"}}, headers=headers
        )
        assert changed.status_code == 200
        assert (await client.get(snapshot_url)).json() == snapshot
        artifact = await store.load_request(document_id=job.document_id)
        data = N8nAnalysisOrchestrator._build_data(artifact)
        assert data["prompt_snapshot_digest"] == snapshot["digest"]
        assert data["prompt_snapshot_ref"] == artifact.submission.prompt_reference
        assert "FIRST" not in str(data) and "SECOND" not in str(data)
        client.cookies.clear()
        assert (await client.get(snapshot_url)).status_code == 404


async def test_snapshot_changes_actual_vlm_payload_and_retry_keeps_same_text(
    monkeypatch,
):
    """Два конкурентных задания передают разные инструкции и одинаковую JSON Schema."""
    sent = []
    http_client = httpx.AsyncClient

    async def infer(request):
        """Захватывает реальные тела запроса VllmStructuredVisionModel."""
        payload = json.loads(request.content)
        sent.append(payload)
        retry = payload["messages"][0]["content"].endswith("RETRY")
        answer = json.dumps({"answer": "ok"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": answer if retry else "invalid"},
                    }
                ]
            },
        )

    monkeypatch.setattr(
        "pdrd_analysis_service.infrastructure.vllm.httpx.AsyncClient",
        lambda **kw: http_client(transport=httpx.MockTransport(infer), **kw),
    )
    model = VllmStructuredVisionModel(
        base_url="http://model/v1",
        model="shared-vlm",
        request_timeout_seconds=5,
        connect_timeout_seconds=5,
        health_timeout_seconds=5,
        max_attempts=2,
        retry_backoff_seconds=0,
        max_retry_num_predict=128,
    )
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }

    async def run(text):
        """Привязывает текст к одной задаче и передаёт модельному адаптеру."""
        with use_prompt_snapshot({"understanding.page": text, "system.retry": "RETRY"}):
            await asyncio.sleep(0)
            prompt = instruction("understanding.page", page_text="исходные данные")
            await model.generate_json(
                prompt=prompt, schema=schema, num_predict=64, seed=2, stage="unit"
            )

    await asyncio.gather(run("ПЕРВАЯ"), run("ВТОРАЯ"))
    assert {row["messages"][0]["content"].splitlines()[0] for row in sent} == {
        "ПЕРВАЯ",
        "ВТОРАЯ",
    }
    assert all("исходные данные" in row["messages"][0]["content"] for row in sent)
    assert len(sent) == 4
    assert sum(row["messages"][0]["content"].endswith("RETRY") for row in sent) == 2
    assert all(
        row["response_format"]["json_schema"]["schema"] == schema for row in sent
    )


def test_understanding_graphical_table_uses_the_catalog_and_keeps_its_schema():
    """Ветка графической таблицы подставляет инструкции, сохраняя контракт строки."""
    data = {
        "page_number": 4,
        "heuristic_page_type": "drawing",
        "extracted_text": "TEST DN 110",
    }
    original, schema = build_understanding_contract(**data)
    texts = {row["id"]: row["base_text"] for row in catalog()}
    texts["understanding.output_format"] = "FORMAT-A\n"
    texts["specification.graphical_rows"] = "GRAPHICAL-ROWS-A"
    with use_prompt_snapshot(texts):
        prompt, patched_schema = build_understanding_contract(**data)
        no_table, no_table_schema = build_understanding_contract(
            **data, include_specification_rows=False
        )
    assert prompt.startswith("FORMAT-A\n") and prompt.endswith("GRAPHICAL-ROWS-A")
    assert prompt != original and "TEST DN 110" in prompt
    assert "GRAPHICAL-ROWS-A" not in no_table
    assert patched_schema == schema
    assert "specification_rows" not in no_table_schema["properties"]


@pytest.mark.skipif(
    os.getenv("PDRD_BROWSER_E2E") != "1", reason="Требуется отдельный headless Edge."
)
def test_editor_headless_edge(runtime):
    """Проверяет настоящее окно PDRD и API на изолированном браузерном профиле."""
    import socket

    import uvicorn
    from playwright.sync_api import sync_playwright

    app, sessions, _ = runtime
    app.mount("/", StaticFiles(directory=Path("frontend/src"), html=True))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        _, port = sock.getsockname()
    origin = f"http://127.0.0.1:{port}"
    app.state.identity_authorizer._settings = (
        app.state.identity_authorizer._settings.model_copy(
            update={"public_origin": origin}
        )
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            try:
                guest = browser.new_page()
                guest.route(
                    "**/api/v1/auth/session",
                    lambda route: route.fulfill(json={"authenticated": False}),
                )
                guest.goto(origin)
                assert guest.locator("[data-prompts-open]").is_disabled()

                def open_as(name, width):
                    """Открывает независимый браузерный контекст без рабочих cookies."""
                    context = browser.new_context(
                        viewport={"width": width, "height": 820}
                    )
                    context.add_cookies(
                        [{"name": "pdrd_session", "value": name, "url": origin}]
                    )
                    page = context.new_page()
                    page.route(
                        "**/api/v1/auth/session",
                        lambda route: route.fulfill(
                            json={
                                "authenticated": True,
                                "user": {
                                    "user_id": "test",
                                    "display_name": name,
                                    "permissions": [],
                                },
                                "session": {"session_id": str(sessions[name])},
                                "csrf_token": f"csrf-{name}",
                            }
                        ),
                    )
                    page.goto(origin)
                    page.locator("[data-prompts-open]").click()
                    page.wait_for_selector("[data-prompts-panel]:not([hidden])")
                    assert page.get_by_text(
                        "Промптами извлечения спецификаций управляет Spec Extracting AI.",
                        exact=False,
                    ).is_visible()
                    assert (
                        page.locator('[role="tab"][data-prompt-id^="spec."]').count()
                        == 0
                    )
                    return page

                first = open_as("first", 1300)
                first.locator("[data-prompts-group]").select_option(
                    label="Извлечение данных"
                )
                editor = first.locator("[data-prompts-text]")
                tab = first.locator('[data-prompt-id="understanding.page"]')
                tab.click()
                original = editor.input_value()
                text = "Временная инструкция. " * 600
                editor.fill(text)
                first.locator('[data-prompt-id="understanding.facts"]').click()
                tab.click()
                assert editor.input_value() == text
                first.locator("[data-prompts-apply]").click()
                first.wait_for_selector(
                    "[data-session-prompts]:not([open])", state="attached"
                )
                first.locator("[data-prompts-open]").click()
                first.wait_for_selector("[data-prompts-panel]:not([hidden])")
                assert editor.input_value() == text
                second = open_as("second", 390)
                second.locator("[data-prompts-group]").select_option(
                    label="Извлечение данных"
                )
                second.locator('[data-prompt-id="understanding.page"]').click()
                assert second.locator("[data-prompts-text]").input_value() == original
                first.locator("[data-prompts-restore]").click()
                first.wait_for_function(
                    "(expected) => document.querySelector('[data-prompts-text]').value === expected",
                    arg=original,
                )
                assert (
                    second.locator("[data-session-prompts]").bounding_box()["width"]
                    <= 390
                )
                editor.fill("Черновик перед закрытием")
                first.once("dialog", lambda event: event.dismiss())
                first.keyboard.press("Escape")
                assert first.locator("[data-session-prompts]").is_visible()
                first.once("dialog", lambda event: event.accept())
                first.keyboard.press("Escape")
                first.locator("[data-prompts-open]").click()
                first.wait_for_selector("[data-prompts-panel]:not([hidden])")
                assert editor.input_value() == original
                sessions.pop("first")
                editor.fill("Сессия уже завершена")
                first.locator("[data-prompts-apply]").click()
                first.wait_for_selector("[data-prompts-open]:disabled")
                assert not first.locator("[data-session-prompts]").is_visible()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=8)
