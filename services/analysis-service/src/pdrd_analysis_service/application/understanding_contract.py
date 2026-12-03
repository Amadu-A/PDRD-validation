# services/analysis-service/src/pdrd_analysis_service/application/understanding_contract.py

"""Компактный запрос Understanding без удаления полей, фактов или ёмкости массивов."""

from pdrd_analysis_service.application.json_schemas import build_page_facts_schema
from pdrd_analysis_service.application.prompt_catalog import instruction
from pdrd_analysis_service.application.prompts import build_page_understanding_prompt
from pdrd_analysis_service.domain.visual_specification import visual_rows_schema


def build_understanding_contract(
    *,
    page_number: int,
    heuristic_page_type: str,
    extracted_text: str,
    max_facts: int = 12,
    max_equipment: int = 0,
    max_graphical_targets: int = 0,
    include_specification_rows: bool = True,
) -> tuple[str, dict]:
    """Разрешает опускать пустые атрибуты записей, сохраняя все известные данные и grounding."""
    schema = build_page_facts_schema(
        max_facts,
        max_equipment,
        max_graphical_targets,
    )
    fields = schema["properties"]
    if "document_facts" in fields:
        fields["specification_rows"] = visual_rows_schema()
        schema["required"].append("specification_rows")
        fields["specification_notes"] = {
            "type": "array",
            "maxItems": 40,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "text": {"type": "string", "maxLength": 700},
                    "bbox": {
                        "type": "array",
                        "minItems": 4,
                        "maxItems": 4,
                        "items": {"type": "number", "minimum": 0, "maximum": 1000},
                    },
                },
                "required": ["text", "bbox"],
            },
        }
        fields["document_facts"]["items"]["required"] = [
            "kind",
            "subject_type",
            "identifier",
            "property_type",
            "property_name",
            "value_raw",
            "unit_raw",
            "evidence_text",
            "visual_regions",
        ]
    if not include_specification_rows:
        # Состав уже прочитан единственным источником. Нетабличные факты и
        # графические детали остаются в контракте, полный парсер строк не нужен.
        fields.pop("specification_rows", None)
        fields.pop("specification_notes", None)
        if "specification_rows" in schema["required"]:
            schema["required"].remove("specification_rows")
    if "equipment_identities" in fields:
        fields["equipment_identities"]["items"]["required"] = [
            "model",
            "evidence_text",
            "status",
            "confidence",
        ]
    record_fields = " и ".join(
        name for name in ("document_facts", "equipment_identities") if name in fields
    )
    sparse_instruction = (
        instruction("understanding.sparse_fields", record_fields=record_fields)
        if record_fields
        else ""
    )
    prompt = build_page_understanding_prompt(
        page_number=page_number,
        heuristic_page_type=heuristic_page_type,
        extracted_text=extracted_text,
        max_facts=max_facts,
        max_equipment=max_equipment,
        max_graphical_targets=max_graphical_targets,
    ) + instruction(
        "understanding.compact_response", sparse_instruction=sparse_instruction
    )
    if max_facts > 0 and include_specification_rows:
        # Порядок полей влияет на порядок генерации: строки не должны оставаться
        # после развёрнутых интерпретаций той же таблицы.
        schema["properties"] = {
            "specification_rows": fields["specification_rows"],
            **fields,
        }
        prompt += instruction("specification.graphical_rows")
    return instruction("understanding.output_format") + prompt, schema
