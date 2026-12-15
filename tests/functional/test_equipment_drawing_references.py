# tests/functional/test_equipment_drawing_references.py

"""Проверка цепочки Spec → столбцы PDF → позиции схемы → обновление EQ."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pdrd_analysis_service.application.equipment_pipeline import (
    compare_equipment_stage,
    equipment_search_inputs,
)
from pdrd_analysis_service.domain.equipment_specification import (
    table_equipment_records,
    validated_specification,
)
from pdrd_api_gateway.application.use_cases.equipment_update import inventory_pages
from pdrd_document_service.application.ports.specification_extraction import (
    SpecificationExtraction,
)
from pdrd_document_service.application.use_cases.enrich_specification import (
    EnrichSpecification,
)
from pdrd_document_service.domain.pdf import (
    PdfDocument,
    PdfNormalizedBoundingBox,
    PdfPage,
    PdfPageType,
    PdfTextWord,
)


def _word(text, y):
    """Создаёт адрес исходной надписи без генерации изображения."""
    return PdfTextWord(text, PdfNormalizedBoundingBox(57, y, 85, y + 17), 0, y, 0)


async def _extract(*, quantity="10", brand="VALTEC", duplicate=False):
    """Воспроизводит различие между Brand и маркой из отдельного столбца PDF."""
    name = "Воздухоотводчик автоматический"
    original = {
        "Caption": name + " VT.502.N.04 VALTEC",
        "Units": "шт.",
        "Quantity": quantity,
        "Brand": brand,
        "Pages": "25",
        "UserComment1": "example",
        "Note": "",
        "Article": "",
    }
    native = {
        "items": [
            {
                "item_id": "physical",
                "position": "7.34.1-",
                "name": name,
                "model": "VT.502.N.04",
                "manufacturer": "VALTEC",
                "Caption": name + "; VT.502.N.04; VALTEC",
                "Units": "шт.",
                "Quantity": quantity,
                "source_pages": [25],
                "raw_values": [
                    [
                        {
                            "text": "7.34.1-",
                            "bbox": {
                                "x_min": 52,
                                "y_min": 302,
                                "x_max": 90,
                                "y_max": 320,
                            },
                        }
                    ]
                ],
                "source_regions": [
                    {
                        "page": 25,
                        "row_id": "physical",
                        "x_min": 47,
                        "y_min": 302,
                        "x_max": 988,
                        "y_max": 339,
                    }
                ],
            }
        ],
    }
    words = tuple(_word(f"7.34.{i}", 50 * i) for i in range(1, 12))
    drawing = PdfPage(18, PdfPageType.SCHEME, "", 600, 900, b"", words)
    table = replace(
        drawing,
        number=25,
        page_type=PdfPageType.SPECIFICATION,
        equipment_specification=native,
        text_words=(_word("7.34.1-", 303), _word("7.34.10", 321)),
    )
    result = SpecificationExtraction(
        "sample",
        {"items": [original] * (2 if duplicate else 1)},
        (),
        "completed",
        "8" * 64,
    )
    extractor = AsyncMock()
    extractor.extract.return_value = result
    doc = await EnrichSpecification(extractor).execute(
        document=PdfDocument(25, (drawing, table)),
        content=b"test",
        file_name="test.pdf",
        project_code="example",
    )
    assert extractor.extract.await_args.kwargs["pages"] == (25,)
    spec = validated_specification(doc.pages[-1].equipment_specification, 25)
    assert spec["items"][0]["external_original"] == original
    return spec


async def test_specification_brand_is_not_the_model_and_refs_survive_update():
    """Связь по марке не даёт оснований присваивать выноске режим из таблицы."""
    spec = await _extract()
    table = {
        "page_number": 25,
        "facts": {
            "equipment_specification": spec,
            "equipment_identities": list(table_equipment_records(spec, 25)),
        },
    }
    pages = [{"page_number": 18, "facts": {}}, table]
    (product,) = equipment_search_inputs(pages)
    assert (product["manufacturer"], product["model"]) == ("VALTEC", "VT.502.N.04")
    assert table["facts"]["equipment_identities"][0]["item_type"] == "serial_equipment"
    assert "7.34" not in str(product)
    state = {"status": "completed", "revision": 1, "results": []}
    report = compare_equipment_stage(pages, state)
    (row,) = report["positions"]
    assert row["pages"] == [18, 25] and row["quantity"] == "10"
    parts = row["occurrences"]
    assert len(parts) == 11
    refs = [part for part in parts if part["page"] == 18]
    assert {part["object_ref"] for part in refs} == {f"7.34.{i}" for i in range(1, 11)}
    assert all(
        part["link_status"] == "candidate"
        and part["reason_code"] == "identity_uncertain"
        and part["visual_regions"]
        and not part["parameters"]
        and not part["quantity"]
        for part in refs
    )
    restored = inventory_pages(report["inventory"])
    restored[0]["facts"]["equipment_specification"] = spec
    update = compare_equipment_stage(restored, {**state, "revision": 2})
    assert {
        part["occurrence_id"] for part in update["positions"][0]["occurrences"]
    } == {part["occurrence_id"] for part in parts}
    assert (
        len(compare_equipment_stage([table], state)["positions"][0]["occurrences"]) == 1
    )


@pytest.mark.parametrize(
    "kwargs", [{"duplicate": True}, {"quantity": "9"}, {"brand": "Другая марка"}]
)
async def test_drawing_refs_require_unique_compatible_row(kwargs):
    """Не связываем чертёж с неоднозначной строкой или несовместимым диапазоном."""
    spec = await _extract(**kwargs)
    assert all(not row.get("drawing_references") for row in spec["items"])
    if "quantity" not in kwargs:
        assert all(not row["source_regions"] for row in spec["items"])
