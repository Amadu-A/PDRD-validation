# services/api-gateway/src/pdrd_api_gateway/infrastructure/orchestration/n8n.py

"""HTTP adapter запуска PDRD workflow через n8n."""

import json
from pathlib import Path
from typing import Any

import httpx

from pdrd_api_gateway.application.ports.artifacts import (
    AnalysisRequestArtifacts,
)
from pdrd_api_gateway.application.ports.orchestration import (
    AnalysisOrchestrationError,
    AnalysisOrchestrationTransientError,
)
from pdrd_api_gateway.core.settings import (
    OrchestrationSettings,
)
from pdrd_api_gateway.domain.analysis_submission import (
    AnalysisSourceMode,
)
from pdrd_api_gateway.domain.prompt_snapshot import (
    project_context_prompt_version,
    read_snapshot,
)
from pdrd_api_gateway.infrastructure.orchestration.project_context import (
    read_project_context_runtime,
)

_RETRYABLE_HTTP_STATUSES = frozenset(
    {
        408,
        425,
        429,
        502,
        503,
        504,
    }
)


def _is_retryable_http_status(
    status_code: int,
) -> bool:
    """Отличает недоступность n8n ingress от ошибки уже запущенного workflow."""
    return status_code in _RETRYABLE_HTTP_STATUSES


class N8nAnalysisOrchestrator:
    """Запускает один из трёх опубликованных V2 workflow."""

    def __init__(
        self,
        *,
        settings: OrchestrationSettings,
        analysis_url: str,
    ) -> None:
        """Сохраняет настройки n8n adapter."""
        self._settings = settings
        self._analysis_url = analysis_url

    async def execute(
        self,
        *,
        artifacts: AnalysisRequestArtifacts,
    ) -> dict[
        str,
        Any,
    ]:
        """Передаёт исходные файлы и immutable snapshot в n8n."""
        submission = artifacts.submission

        endpoint = self._resolve_endpoint(
            submission.source_mode,
        )

        files = self._build_files(
            artifacts,
        )

        data = self._build_data(
            artifacts,
        )
        if submission.use_explanatory_note:
            data["project_context_prompt_version"] = project_context_prompt_version(
                submission.prompt_snapshot,
                await read_project_context_runtime(self._analysis_url),
            )

        url = (
            self._settings.base_url.rstrip(
                "/",
            )
            + endpoint
        )

        timeout = httpx.Timeout(
            timeout=(self._settings.request_timeout_seconds),
            connect=(self._settings.connect_timeout_seconds),
        )

        try:
            async with httpx.AsyncClient(
                timeout=timeout,
            ) as client:
                response = await client.post(
                    url,
                    files=files,
                    data=data,
                )

                response.raise_for_status()

        except httpx.HTTPStatusError as error:
            error_type = (
                AnalysisOrchestrationTransientError
                if _is_retryable_http_status(
                    error.response.status_code,
                )
                else AnalysisOrchestrationError
            )

            raise error_type(
                f"n8n workflow завершился HTTP ошибкой: {error.response.status_code}.",
            ) from error

        except (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ) as error:
            raise (
                AnalysisOrchestrationTransientError(
                    "Временная transport-ошибка "
                    "HTTP-запроса к n8n: "
                    f"{type(error).__name__}: "
                    f"{error}",
                )
            ) from error

        except httpx.HTTPError as error:
            raise AnalysisOrchestrationError(
                "Не удалось выполнить "
                "HTTP-запрос к n8n: "
                f"{type(error).__name__}: {error}",
            ) from error

        try:
            payload = response.json()

        except ValueError as error:
            raise AnalysisOrchestrationError(
                "n8n вернул невалидный JSON.",
            ) from error

        if not isinstance(
            payload,
            dict,
        ):
            raise AnalysisOrchestrationError(
                "n8n должен вернуть JSON object.",
            )

        if (
            payload.get(
                "status",
            )
            != "completed"
        ):
            raise AnalysisOrchestrationError(
                "n8n workflow не подтвердил успешное завершение анализа.",
            )

        if artifacts.submission.prompt_snapshot is not None:
            expected = read_snapshot(artifacts.submission.prompt_snapshot)["digest"]
            if payload.pop("prompt_snapshot_digest", None) != expected:
                raise AnalysisOrchestrationError(
                    "Опубликованный workflow не подтвердил снимок промптов. Обновите workflow."
                )
        return payload

    @staticmethod
    def _build_data(
        artifacts: AnalysisRequestArtifacts,
    ) -> dict[
        str,
        str,
    ]:
        """Формирует multipart form fields для orchestration."""
        submission = artifacts.submission

        data: dict[
            str,
            str,
        ] = {
            "document_id": str(
                submission.document_id,
            ),
            "use_document_context": "true"
            if submission.use_document_context
            else "false",
            "use_equipment_web_search": (
                "true" if submission.use_equipment_web_search else "false"
            ),
            "allow_unverified_equipment_sources": (
                "true" if submission.allow_unverified_equipment_sources else "false"
            ),
            "use_explanatory_note": (
                "true" if submission.use_explanatory_note else "false"
            ),
        }

        if submission.pages is not None:
            data["pages"] = submission.pages

        if submission.prompt_reference is not None:
            data["prompt_snapshot_ref"] = submission.prompt_reference
            data["prompt_snapshot_digest"] = read_snapshot(submission.prompt_snapshot)[
                "digest"
            ]

        if submission.use_explanatory_note:
            if submission.note_start_page is None or submission.note_end_page is None:
                raise AnalysisOrchestrationError(
                    "Для включённого контекста ПЗ отсутствует диапазон страниц.",
                )

            data["note_start_page"] = str(
                submission.note_start_page,
            )

            data["note_end_page"] = str(
                submission.note_end_page,
            )

        snapshot = artifacts.normative_snapshot

        if snapshot is not None:
            data["normative_section_id"] = str(
                snapshot.section_id,
            )

            data["normative_document_ids"] = json.dumps(
                [
                    str(
                        document_id,
                    )
                    for document_id in snapshot.document_ids
                ],
                ensure_ascii=False,
                separators=(
                    ",",
                    ":",
                ),
            )

            data["user_package_document_ids"] = json.dumps(
                [
                    str(
                        document_id,
                    )
                    for document_id in snapshot.user_package_document_ids
                ],
                ensure_ascii=False,
                separators=(
                    ",",
                    ":",
                ),
            )

            if submission.prompt_reference is None:
                data["normative_system_prompt"] = snapshot.system_prompt

            technical_assignment = snapshot.technical_assignment

            if technical_assignment is not None:
                data["technical_assignment_id"] = str(
                    technical_assignment.technical_assignment_id,
                )

                data["technical_assignment_analysis_document_id"] = str(
                    technical_assignment.analysis_document_id,
                )

        return data

    def _resolve_endpoint(
        self,
        source_mode: AnalysisSourceMode,
    ) -> str:
        """Возвращает webhook для режима заявки."""
        if source_mode is AnalysisSourceMode.PDF_ONLY:
            return self._settings.pdf_webhook_path

        if source_mode is AnalysisSourceMode.CAD_ONLY:
            return self._settings.cad_webhook_path

        if source_mode is AnalysisSourceMode.PDF_CAD:
            return self._settings.pdf_cad_webhook_path

        raise AnalysisOrchestrationError(
            f"Неизвестный source_mode: {source_mode}.",
        )

    @staticmethod
    def _build_files(
        artifacts: AnalysisRequestArtifacts,
    ) -> dict[
        str,
        tuple[
            str,
            bytes,
            str,
        ],
    ]:
        """Формирует multipart files для orchestration."""
        submission = artifacts.submission

        files: dict[
            str,
            tuple[
                str,
                bytes,
                str,
            ],
        ] = {}

        if artifacts.pdf_content is not None:
            pdf_file_name = submission.pdf_file_name or "document.pdf"

            files["pdf"] = (
                pdf_file_name,
                artifacts.pdf_content,
                "application/pdf",
            )

        if artifacts.cad_content is not None:
            cad_file_name = submission.cad_file_name or "drawing.dxf"

            files["cad"] = (
                cad_file_name,
                artifacts.cad_content,
                (
                    N8nAnalysisOrchestrator._cad_mime_type(
                        cad_file_name,
                    )
                ),
            )

        if submission.source_mode is AnalysisSourceMode.PDF_ONLY and "pdf" not in files:
            raise AnalysisOrchestrationError(
                "Для pdf_only отсутствует сохранённый PDF.",
            )

        if submission.source_mode is AnalysisSourceMode.CAD_ONLY and "cad" not in files:
            raise AnalysisOrchestrationError(
                "Для cad_only отсутствует сохранённый CAD.",
            )

        if submission.source_mode is AnalysisSourceMode.PDF_CAD and (
            "pdf" not in files or "cad" not in files
        ):
            raise AnalysisOrchestrationError(
                "Для pdf_cad требуются PDF и CAD.",
            )

        return files

    @staticmethod
    def _cad_mime_type(
        file_name: str,
    ) -> str:
        """Возвращает MIME type CAD upload."""
        extension = Path(
            file_name,
        ).suffix.lower()

        if extension == ".dxf":
            return "application/dxf"

        return "application/octet-stream"
