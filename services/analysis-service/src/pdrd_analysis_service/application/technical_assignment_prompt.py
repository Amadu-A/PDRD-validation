# services/analysis-service/src/pdrd_analysis_service/application/technical_assignment_prompt.py

"""Prompt независимой T-first проверки проектного листа."""

import json

from pdrd_analysis_service.application.prompt_catalog import base_text, instruction
from pdrd_analysis_service.domain.analysis import (
    PageFacts,
)
from pdrd_analysis_service.domain.technical_assignment_validation import (
    TechnicalAssignmentRequirement,
)

TECHNICAL_ASSIGNMENT_VALIDATION_SYSTEM_PROMPT = base_text("technical_assignment.system")


def build_technical_assignment_check_prompt(
    *,
    page_number: int,
    extracted_text: str,
    page_facts: PageFacts,
    requirements: tuple[
        TechnicalAssignmentRequirement,
        ...,
    ],
    requirement_text_limit: int,
) -> str:
    """Формирует compact prompt для одного T validation batch."""
    facts_payload = {
        "discipline": page_facts.discipline,
        "page_type": page_facts.page_type,
        "summary": page_facts.summary,
        "objects": list(
            page_facts.objects,
        ),
        "connections": list(
            page_facts.connections,
        ),
        "labels": list(
            page_facts.labels,
        ),
    }

    requirement_payload: list[
        dict[
            str,
            object,
        ]
    ] = []

    for requirement in requirements:
        normalized_text = requirement.text.strip()

        requirement_payload.append(
            {
                "requirement_id": requirement.requirement_id,
                "requirement_index": (requirement.requirement_index),
                "technical_assignment_page": (requirement.page),
                "strength": requirement.strength,
                "scopes": list(
                    requirement.scopes,
                ),
                "normative_refs": list(
                    requirement.normative_refs,
                ),
                "text": normalized_text[:requirement_text_limit],
            }
        )

    facts_json = json.dumps(
        facts_payload,
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    requirements_json = json.dumps(
        requirement_payload,
        ensure_ascii=False,
        separators=(
            ",",
            ":",
        ),
    )

    return instruction(
        "technical_assignment.check",
        technical_assignment_validation_system_prompt=instruction(
            "technical_assignment.system"
        ),
        page_number=page_number,
        facts_json=facts_json,
        input_4=extracted_text[:5500],
        requirements_json=requirements_json,
    ).strip()
