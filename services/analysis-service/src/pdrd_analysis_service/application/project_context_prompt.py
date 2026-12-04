# services/analysis-service/src/pdrd_analysis_service/application/project_context_prompt.py

"""Prompt классификации выбранного диапазона ПЗ."""

import json

from pdrd_analysis_service.application.prompt_catalog import instruction
from pdrd_analysis_service.domain.project_context import (
    ProjectContextPage,
)


def build_project_context_classification_prompt(
    pages: tuple[
        ProjectContextPage,
        ...,
    ],
) -> str:
    """Формирует prompt без поиска проектных ошибок."""
    payload = [
        {
            "page": page.page_number,
            "text": page.text[:2200],
        }
        for page in pages
    ]

    return instruction(
        "project_context.validate",
        pages_data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    ).strip()
