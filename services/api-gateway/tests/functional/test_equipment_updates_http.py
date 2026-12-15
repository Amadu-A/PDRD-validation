# services/api-gateway/tests/functional/test_equipment_updates_http.py

"""HTTP дополнения принимает только версии и соблюдает закрытый канал Review."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pdrd_api_gateway.core.settings import Settings
from pdrd_api_gateway.transport.http.dependencies import get_container
from pdrd_api_gateway.transport.http.identity_authorization import required_permission
from pdrd_api_gateway.transport.http.routers import equipment_search


def test_public_import_cannot_supply_findings_or_bypass_review_channel(monkeypatch):
    """Нельзя передать чужие оригиналы, actor, либо команду с другого сайта."""
    job_id = uuid4()
    settings = Settings(
        _env_file=None,
        review={
            "enabled": True,
            "controlled_access": True,
            "actor": "engineer:test",
            "ui_key": "u" * 40,
            "internal_key": "i" * 40,
        },
    )
    managed = AsyncMock(return_value={"job_id": str(job_id), "revision": 6})
    container = SimpleNamespace(
        settings=settings, manage_review=SimpleNamespace(execute=managed)
    )
    proposal = {
        "revision": 20,
        "findings": [{"finding_id": "EQ-server", "comment": "Серверное замечание"}],
    }
    builder = SimpleNamespace(execute=AsyncMock(return_value=proposal))
    monkeypatch.setattr(
        equipment_search, "build_equipment_update", lambda container: builder
    )
    app = FastAPI()
    app.state.identity_authorizer = None
    app.include_router(equipment_search.router)
    app.dependency_overrides[get_container] = lambda: container
    endpoint = f"/api/v1/analyses/{job_id}/review/equipment-updates"
    command = {"revision": 20, "expected_revision": 5}
    headers = {"X-PDRD-Review-Key": "u" * 40, "Origin": "http://testserver"}
    with TestClient(app) as client:
        assert client.post(endpoint, json=command).status_code == 403
        assert (
            client.post(
                endpoint,
                json=command,
                headers={**headers, "Origin": "https://other.example"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                endpoint,
                json={**command, "findings": [{"finding_id": "forged"}]},
                headers=headers,
            ).status_code
            == 422
        )
        managed.assert_not_awaited()
        response = client.post(endpoint, json=command, headers=headers)
    assert response.status_code == 200
    builder.execute.assert_awaited_once_with(job_id=job_id, revision=20)
    assert managed.await_args.kwargs["operation"] == "equipment_update"
    assert managed.await_args.kwargs["command"]["findings"] == proposal["findings"]
    assert required_permission("POST", endpoint) == ("review.findings.decide",)


@pytest.mark.parametrize(
    "suffix,media",
    [("report.pdf", "application/pdf"), ("documents.zip", "application/zip")],
)
def test_export_pins_server_revision_and_does_not_accept_report_body(
    monkeypatch, suffix, media
):
    """Браузер выбирает версию; содержание и документы берутся только из серверного отчёта."""
    job_id = uuid4()
    reader = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(document_id=uuid4()))
    )
    settings = Settings(_env_file=None)
    container = SimpleNamespace(settings=settings, get_analysis_job=reader)
    proposal = {
        "job_id": str(job_id),
        "revision": 7,
        "search": {"status": "completed"},
        "report": {"models": []},
    }
    builder = SimpleNamespace(execute=AsyncMock(return_value=proposal))
    export = AsyncMock(return_value=b"fixture")
    monkeypatch.setattr(
        equipment_search, "build_equipment_update", lambda container: builder
    )
    monkeypatch.setattr(equipment_search.ExportEquipmentBundle, "execute", export)
    app = FastAPI()
    app.include_router(equipment_search.router)
    app.dependency_overrides[get_container] = lambda: container
    endpoint = f"/api/v1/analyses/{job_id}/equipment-search/{suffix}"
    with TestClient(app) as client:
        assert client.get(endpoint).status_code == 422
        response = client.get(endpoint + "?revision=7")
    assert response.status_code == 200 and response.headers["content-type"].startswith(
        media
    )
    assert "r7." in response.headers["content-disposition"]
    builder.execute.assert_awaited_once_with(job_id=job_id, revision=7)
    assert export.await_args.args[0] is proposal


def test_complete_bundle_streams_automatic_pdf_for_requested_revision(monkeypatch):
    """Настоящий обработчик ZIP привязывает PDF анализа к завершённому EQ той же работы."""
    from io import BytesIO
    from zipfile import ZipFile

    from pdrd_api_gateway.transport.http import project_bundle

    job_id = uuid4()
    proposal = {
        "job_id": str(job_id),
        "revision": 7,
        "search": {"status": "completed"},
        "report": {"positions": []},
    }
    builder = SimpleNamespace(execute=AsyncMock(return_value=proposal))
    monkeypatch.setattr(
        project_bundle, "build_equipment_update", lambda container: builder
    )
    monkeypatch.setattr(
        project_bundle.HttpEquipmentExport,
        "report_pdf",
        AsyncMock(return_value=b"%PDF-table"),
    )
    annotated = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(content=b"%PDF-auto", file_name="test.pdf")
        )
    )
    container = SimpleNamespace(
        settings=Settings(_env_file=None),
        get_analysis_job=SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(document_id=uuid4()))
        ),
        get_analysis_annotated_pdf=annotated,
    )
    app = FastAPI()
    app.include_router(equipment_search.router)
    app.dependency_overrides[get_container] = lambda: container
    url = f"/api/v1/analyses/{job_id}/equipment-search/documents.zip?include_report=true&revision=7"
    with TestClient(app) as client:
        response = client.get(url)
        assert (
            response.status_code == 200
            and response.headers["content-type"] == "application/zip"
        )
        assert "no-store" in response.headers["cache-control"]
        with ZipFile(BytesIO(response.content)) as archive:
            assert archive.read("report.pdf") == b"%PDF-auto"
        annotated.execute.assert_awaited_once_with(job_id=job_id)
        proposal["revision"] = 8
        assert client.get(url).status_code == 409
