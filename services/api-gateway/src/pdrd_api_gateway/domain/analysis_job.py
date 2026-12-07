# services/api-gateway/src/pdrd_api_gateway/domain/analysis_job.py

"""Domain-модель асинхронного задания анализа документа."""

import secrets
from dataclasses import (
    dataclass,
    field,
)
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from enum import StrEnum
from hashlib import sha256
from typing import ClassVar
from uuid import (
    UUID,
    uuid4,
)

from pdrd_api_gateway.domain.normative_snapshot import (
    NormativeAnalysisSnapshot,
)


class AnalysisJobStatus(StrEnum):
    """Допустимые состояния задания анализа."""

    PENDING = "pending"
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AnalysisProgressStage(StrEnum):
    """Стабильные пользовательские этапы analysis pipeline."""

    EXTRACTING_SOURCES = "extracting_sources"
    PREPARING_CONTEXT = "preparing_context"
    UNDERSTANDING_SHEET = "understanding_sheet"
    BUILDING_DOCUMENT_CONTEXT = "building_document_context"
    CHECKING_TECHNICAL_ASSIGNMENT = "checking_technical_assignment"
    RETRIEVING_REQUIREMENTS = "retrieving_requirements"
    CHECKING_REQUIREMENTS = "checking_requirements"
    CHECKING_CROSS_PAGE_CONSISTENCY = "checking_cross_page_consistency"
    ENRICHING_FINDINGS = "enriching_findings"
    FINALIZING_FINDINGS = "finalizing_findings"
    BUILDING_RESULT = "building_result"

    @property
    def current(
        self,
    ) -> int:
        """Возвращает порядковый номер этапа."""
        return _PROGRESS_STAGE_ORDER[self]

    @property
    def message(
        self,
    ) -> str:
        """Возвращает человекочитаемое описание этапа."""
        return _PROGRESS_STAGE_MESSAGES[self]


ANALYSIS_PROGRESS_TOTAL = 11

_PROGRESS_STAGE_ORDER = {
    AnalysisProgressStage.EXTRACTING_SOURCES: 1,
    AnalysisProgressStage.PREPARING_CONTEXT: 2,
    AnalysisProgressStage.UNDERSTANDING_SHEET: 3,
    AnalysisProgressStage.BUILDING_DOCUMENT_CONTEXT: 4,
    AnalysisProgressStage.CHECKING_TECHNICAL_ASSIGNMENT: 5,
    AnalysisProgressStage.RETRIEVING_REQUIREMENTS: 6,
    AnalysisProgressStage.CHECKING_REQUIREMENTS: 7,
    AnalysisProgressStage.CHECKING_CROSS_PAGE_CONSISTENCY: 8,
    AnalysisProgressStage.ENRICHING_FINDINGS: 9,
    AnalysisProgressStage.FINALIZING_FINDINGS: 10,
    AnalysisProgressStage.BUILDING_RESULT: 11,
}

_PROGRESS_STAGE_MESSAGES = {
    AnalysisProgressStage.CHECKING_TECHNICAL_ASSIGNMENT: (
        "T-first: сверяю листы с требованиями технического задания…"
    ),
    AnalysisProgressStage.EXTRACTING_SOURCES: (
        "Извлекаю данные из загруженных документов…"
    ),
    AnalysisProgressStage.PREPARING_CONTEXT: (
        "Готовлю контекст проекта и исходные данные…"
    ),
    AnalysisProgressStage.UNDERSTANDING_SHEET: (
        "Разбираю структуру, объекты и связи на листе…"
    ),
    AnalysisProgressStage.BUILDING_DOCUMENT_CONTEXT: (
        "Строю контекст всех страниц PDF…"
    ),
    AnalysisProgressStage.RETRIEVING_REQUIREMENTS: (
        "Подбираю применимые нормативные требования…"
    ),
    AnalysisProgressStage.CHECKING_REQUIREMENTS: (
        "Сверяю проектное решение с требованиями…"
    ),
    AnalysisProgressStage.CHECKING_CROSS_PAGE_CONSISTENCY: (
        "Проверяю согласованность данных между страницами…"
    ),
    AnalysisProgressStage.ENRICHING_FINDINGS: (
        "Уточняю нормативные основания замечаний…"
    ),
    AnalysisProgressStage.FINALIZING_FINDINGS: ("Формирую итоговые замечания…"),
    AnalysisProgressStage.BUILDING_RESULT: ("Собираю итоговый результат анализа…"),
}


class AnalysisVlmFailure(StrEnum):
    """Безопасные причины провайдера, допустимые в пользовательской карточке."""

    CONTEXT = "context_length_exceeded"
    STRUCTURED_OUTPUT = "unsupported_structured_output"
    SCHEMA = "invalid_json_schema"
    CHAT_TEMPLATE = "chat_template_error"
    MULTIMODAL = "multimodal_input_error"
    PARAMETER = "unsupported_parameter"
    MODEL = "model_not_found"
    OVERLOADED = "provider_overloaded"
    UNAVAILABLE = "provider_unavailable"
    INVALID_REQUEST = "provider_invalid_request"
    UNKNOWN = "provider_unknown_error"
    OUTPUT_BUDGET = "output_budget_exhausted"


_VLM_FAILURE_MESSAGES = {
    AnalysisVlmFailure.CONTEXT: "Запрос и резерв ответа превышают контекстное окно модели.",
    AnalysisVlmFailure.STRUCTURED_OUTPUT: "Провайдер не поддерживает ограничения структурированного ответа.",
    AnalysisVlmFailure.SCHEMA: "Провайдер отклонил JSON Schema этапа.",
    AnalysisVlmFailure.CHAT_TEMPLATE: "Провайдер не смог применить шаблон диалога модели.",
    AnalysisVlmFailure.MULTIMODAL: "Провайдер отклонил изображение или мультимодальный вход.",
    AnalysisVlmFailure.PARAMETER: "Провайдер отклонил параметр генерации.",
    AnalysisVlmFailure.MODEL: "Alias модели недоступен у провайдера.",
    AnalysisVlmFailure.OVERLOADED: "Очередь провайдера переполнена.",
    AnalysisVlmFailure.UNAVAILABLE: "Провайдер модели временно недоступен.",
    AnalysisVlmFailure.INVALID_REQUEST: "Провайдер отклонил запрос модели.",
    AnalysisVlmFailure.UNKNOWN: "Провайдер модели не завершил проверку.",
    AnalysisVlmFailure.OUTPUT_BUDGET: "Полный ответ модели не поместился в бюджет вывода.",
}


class InvalidAnalysisJobTransitionError(ValueError):
    """Ошибка недопустимого перехода между состояниями задания."""


def utc_now() -> datetime:
    """Возвращает текущее время UTC с информацией о timezone."""
    return datetime.now(
        UTC,
    )


@dataclass(slots=True)
class AnalysisJob:
    """Представляет одно пользовательское задание анализа."""

    _ALLOWED_TRANSITIONS: ClassVar[
        dict[
            AnalysisJobStatus,
            frozenset[AnalysisJobStatus],
        ]
    ] = {
        AnalysisJobStatus.PENDING: frozenset(
            {
                AnalysisJobStatus.QUEUED,
                AnalysisJobStatus.FAILED,
                AnalysisJobStatus.CANCELLED,
            }
        ),
        AnalysisJobStatus.QUEUED: frozenset(
            {
                AnalysisJobStatus.PROCESSING,
                AnalysisJobStatus.FAILED,
                AnalysisJobStatus.CANCELLED,
            }
        ),
        AnalysisJobStatus.PROCESSING: frozenset(
            {
                AnalysisJobStatus.QUEUED,
                AnalysisJobStatus.COMPLETED,
                AnalysisJobStatus.FAILED,
                AnalysisJobStatus.CANCELLED,
            }
        ),
        AnalysisJobStatus.COMPLETED: frozenset(),
        AnalysisJobStatus.FAILED: frozenset(),
        AnalysisJobStatus.CANCELLED: frozenset(),
    }

    id: UUID

    document_id: UUID | None = None

    owner_user_id: UUID | None = None

    source_artifacts_deleted_at: datetime | None = None

    guest_access_token_hash: str | None = None

    guest_access_expires_at: datetime | None = None

    # Открытый токен существует только при создании и не попадает в БД.
    guest_access_token: str | None = field(default=None, repr=False)

    normative_snapshot: NormativeAnalysisSnapshot | None = None

    status: AnalysisJobStatus = AnalysisJobStatus.PENDING

    progress_stage: AnalysisProgressStage | None = None
    progress_gpu: dict[str, int] = field(default_factory=dict)

    attempt_count: int = 0

    error_code: str | None = None
    error_message: str | None = None

    created_at: datetime = field(
        default_factory=utc_now,
    )

    updated_at: datetime = field(
        default_factory=utc_now,
    )

    @classmethod
    def create(
        cls,
        *,
        document_id: UUID | None = None,
        normative_snapshot: NormativeAnalysisSnapshot | None = None,
        owner_user_id: UUID | None = None,
        guest_access: bool = False,
    ) -> "AnalysisJob":
        """Создаёт job владельца или ограниченную гостевую ссылку."""
        if owner_user_id is not None and guest_access:
            raise ValueError("Гостевая ссылка не нужна заданию пользователя.")
        token = secrets.token_urlsafe(32) if guest_access else None
        return cls(
            id=uuid4(),
            document_id=document_id,
            normative_snapshot=normative_snapshot,
            owner_user_id=owner_user_id,
            guest_access_token_hash=(
                sha256(token.encode("ascii")).hexdigest() if token else None
            ),
            guest_access_expires_at=(
                utc_now() + timedelta(hours=24) if token else None
            ),
            guest_access_token=token,
        )

    def mark_queued(
        self,
    ) -> None:
        """Помечает успешно опубликованное в очереди задание."""
        self._transition_to(
            AnalysisJobStatus.QUEUED,
        )

    def mark_processing(
        self,
    ) -> None:
        """Помечает задание как выполняемое worker-ом."""
        self._transition_to(
            AnalysisJobStatus.PROCESSING,
        )

        self.attempt_count += 1
        self.error_code = None
        self.error_message = None
        self.progress_stage = None

    def resume_processing_attempt(
        self,
    ) -> None:
        """Учитывает broker redelivery уже processing задания."""
        if self.status is not AnalysisJobStatus.PROCESSING:
            raise InvalidAnalysisJobTransitionError(
                "Повтор processing attempt допустим только из processing.",
            )

        self.attempt_count += 1
        self.error_code = None
        self.error_message = None
        self.progress_stage = None
        self.updated_at = utc_now()

    def update_progress(
        self,
        *,
        stage: AnalysisProgressStage,
        gpu: dict[str, int] | None = None,
    ) -> bool:
        """Обновляет progress только вперёд.

        Late callback предыдущего этапа не имеет права откатить
        пользовательский progress назад.
        """
        if self.status is not AnalysisJobStatus.PROCESSING:
            return False

        if (
            self.progress_stage is not None
            and stage.current < self.progress_stage.current
        ):
            return False

        if stage is not self.progress_stage:
            self.progress_gpu = {}
            if self.vlm_failure_retryable is not None:
                self.error_code = None
                self.error_message = None
        if gpu is not None:
            self.progress_gpu = dict(gpu)
        self.progress_stage = stage
        self.updated_at = utc_now()

        return True

    @property
    def vlm_failure_retryable(self) -> bool | None:
        """Отличает подтверждённый отказ VLM от ошибки транспорта n8n."""
        if not self.error_code or not self.error_code.startswith("vlm_"):
            return None
        return self.error_code.removeprefix("vlm_") in {
            AnalysisVlmFailure.OVERLOADED,
            AnalysisVlmFailure.UNAVAILABLE,
        }

    def record_vlm_failure(self, reason: AnalysisVlmFailure, page: int) -> None:
        """Сохраняет локализованную причину без текста ответа провайдера."""
        self.error_code = f"vlm_{reason.value}"
        self.error_message = f"Страница PDF {page}. {_VLM_FAILURE_MESSAGES[reason]}"

    def mark_requeued(
        self,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        """Возвращает transient/stale processing job в durable queue."""
        self._transition_to(
            AnalysisJobStatus.QUEUED,
        )

        self.progress_stage = None
        self.error_code = error_code[:128]
        self.error_message = error_message[:2000]

    def touch_processing(
        self,
        *,
        changed_at: datetime | None = None,
    ) -> None:
        """Обновляет heartbeat только у processing задания."""
        if self.status is not AnalysisJobStatus.PROCESSING:
            return

        self.updated_at = changed_at or utc_now()

    def mark_completed(
        self,
    ) -> None:
        """Помечает успешно завершённое задание."""
        self._transition_to(
            AnalysisJobStatus.COMPLETED,
        )

        self.error_code = None
        self.error_message = None

    def mark_failed(
        self,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        """Помечает задание как завершённое с ошибкой."""
        self._transition_to(
            AnalysisJobStatus.FAILED,
        )

        if self.vlm_failure_retryable is not None and error_code in {
            "analysis_execution_failed",
            "analysis_transient_retry_exhausted",
        }:
            return
        self.error_code = error_code[:128]
        self.error_message = error_message[:2000]

    def mark_cancelled(
        self,
    ) -> None:
        """Помечает отменённое задание."""
        self._transition_to(
            AnalysisJobStatus.CANCELLED,
        )

    def _transition_to(
        self,
        target_status: AnalysisJobStatus,
    ) -> None:
        """Выполняет разрешённый lifecycle transition."""
        allowed_statuses = self._ALLOWED_TRANSITIONS[self.status]

        if target_status not in allowed_statuses:
            raise InvalidAnalysisJobTransitionError(
                "Недопустимый переход задания анализа: "
                f"{self.status.value} -> {target_status.value}.",
            )

        self.status = target_status
        self.updated_at = utc_now()
