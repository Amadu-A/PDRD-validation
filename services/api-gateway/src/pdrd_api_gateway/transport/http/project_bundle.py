# services/api-gateway/src/pdrd_api_gateway/transport/http/project_bundle.py

"""Общая выдача готового комплекта после штатной проверки прав на выбранный PDF."""

from contextlib import ExitStack
from tempfile import SpooledTemporaryFile

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from pdrd_api_gateway.application.ports.review import ReviewRequestError
from pdrd_api_gateway.application.use_cases.equipment_export import (
    ExportEquipmentBundle,
)
from pdrd_api_gateway.core.equipment_updates import build_equipment_update
from pdrd_api_gateway.infrastructure.equipment_export import HttpEquipmentExport
from pdrd_api_gateway.infrastructure.equipment_search import EquipmentSearchClient


async def project_bundle(
    container, job_id, revision, project_pdf, *, review_revision=None
):
    """Проверяет версию EQ и все файлы до передачи браузеру первого байта."""
    if revision < 1:
        raise HTTPException(422, "Не указана версия EQ.")
    exporter = ExportEquipmentBundle(
        HttpEquipmentExport(
            EquipmentSearchClient(container.settings.equipment_search),
            container.settings.document_service,
        )
    )
    with ExitStack() as context:
        stream = context.enter_context(
            SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode="w+b")
        )
        try:
            proposal = await build_equipment_update(container).execute(
                job_id=job_id, revision=revision
            )
            if proposal.get("revision") != revision or str(
                proposal.get("job_id")
            ) != str(job_id):
                raise HTTPException(409, "Запрошенная версия EQ недоступна.")
            await exporter.write_project_bundle(
                proposal,
                stream,
                project_pdf=project_pdf,
                review_revision=review_revision,
            )
        except ReviewRequestError as error:
            raise HTTPException(error.status_code, error.detail) from error
        except httpx.HTTPError as error:
            raise HTTPException(502, "Не удалось получить данные комплекта.") from error
        # Жизненный цикл файла продолжается после возврата ответа из обработчика.
        cleanup = context.pop_all()

    def chunks():
        try:
            while data := stream.read(256 * 1024):
                yield data
        finally:
            cleanup.close()

    edition = "auto" if review_revision is None else f"review-{review_revision}"
    return StreamingResponse(
        chunks(),
        media_type="application/zip",
        background=BackgroundTask(cleanup.close),
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"attachment; filename=pdrd-{job_id}-{edition}-eq-{revision}.zip",
        },
    )
