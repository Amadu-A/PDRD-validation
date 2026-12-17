# tests/functional/test_equipment_bundle_export.py

"""Самостоятельный PDF и ZIP используют новую EQ-версию и точные сохранённые байты."""

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import fitz
import pytest
from pdrd_api_gateway.application.ports.review import ReviewRequestError
from pdrd_api_gateway.application.use_cases.equipment_export import (
    ExportEquipmentBundle,
)
from pdrd_document_service.application.use_cases.equipment_report import (
    ExportEquipmentReport,
)
from pdrd_document_service.infrastructure.pdf.equipment_report import (
    PyMuPdfEquipmentReportWriter,
)


class Documents:
    """Подменяет транспорт, сохраняя настоящий Unicode PDF renderer."""

    def __init__(self, content=b"%PDF-1.7 manufacturer"):
        """Запоминает immutable snapshot и обращения по source ID."""
        self.content = content
        self.calls = []

    async def document(self, source_id):
        """Отдаёт только фактически использованный документ."""
        self.calls.append(source_id)
        return self.content, "application/pdf"

    async def report_pdf(self, job_id, revision, rows):
        """Создаёт реальный PDF без исходного проектного PDF и устаревших замечаний."""
        return ExportEquipmentReport(PyMuPdfEquipmentReportWriter()).execute(
            job_id=job_id, revision=revision, rows=rows
        )


def proposal():
    """Две позиции используют один snapshot с неизменяемым SHA."""
    row = {
        "specification_caption": "Счётчик воды ВСКМ 90-20",
        "pages": [26],
        "item_type": "serial_equipment",
        "stage_status": "comparison_completed",
        "reason": "Сравнение выполнено.",
        "document": {
            "source_id": "EQ-used",
            "sha256": sha256(b"%PDF-1.7 manufacturer").hexdigest(),
            "applicability": "exact_match",
            "trust_status": "unverified_user_override",
            "final_url": "https://maker.example/doc",
        },
        "comparisons": [
            {
                "property_name": "flow_rate",
                "project_value": "2",
                "project_unit": "м3/ч",
                "manufacturer_value": "2",
                "manufacturer_unit": "м3/ч",
                "source_page": 3,
                "explanation": "Условия требуют проверки.",
            }
        ],
    }
    return {
        "job_id": "eq-job",
        "revision": 8,
        "search": {"status": "completed"},
        "report": {"positions": [row, dict(row)]},
    }


async def test_pdf_and_bundle_pin_revision_and_deduplicate_saved_bytes(tmp_path):
    """Все позиции остаются в отчёте, общий документ кладётся один раз, digest проверен."""
    documents = Documents()
    content = await ExportEquipmentBundle(documents).execute(proposal(), bundle=True)
    with ZipFile(BytesIO(content)) as archive:
        assert set(archive.namelist()) == {
            "eq-report.pdf",
            "manifest.json",
            "documents/EQ-used.pdf",
        }
        manifest = json.loads(archive.read("manifest.json"))
        pdf = archive.read("eq-report.pdf")
        assert manifest["revision"] == 8 and len(manifest["positions"]) == 2
        assert sha256(pdf).hexdigest() == manifest["report_sha256"]
        assert archive.read("documents/EQ-used.pdf") == documents.content
    with fitz.open(stream=pdf, filetype="pdf") as rendered:
        text = "".join(page.get_text() for page in rendered)
        assert "Счётчик воды" in text and "Версия EQ: 8" in text
        assert "26" in text and "2 м3/ч" in text
    assert documents.calls == ["EQ-used"]


@pytest.mark.parametrize("case", ["running", "wrong_sha", "unsafe_id", "too_large"])
async def test_bundle_never_silently_loses_or_substitutes_documents(case):
    """Отказ вместо выдачи неполного архива, чужих байтов или незавершённого отчёта."""
    value = proposal()
    if case == "running":
        value["search"]["status"] = "running"
    if case == "wrong_sha":
        value["report"]["positions"][0]["document"]["sha256"] = "0" * 64
    if case == "unsafe_id":
        value["report"]["positions"][0]["document"]["source_id"] = "EQ-../../secret"
    with pytest.raises(ReviewRequestError):
        await ExportEquipmentBundle(
            Documents(), max_bytes=1 if case == "too_large" else 100_000_000
        ).execute(value, bundle=True)


@pytest.mark.parametrize("review", [None, 9])
async def test_project_bundle_is_revision_bound_and_passport_only(review):
    """Два адреса одного паспорта, справочник и запрет тиражирования не создают четырёх файлов."""
    data = proposal()
    with fitz.open() as pdf:
        pdf.new_page().insert_text((20, 30), "EX-100")
        original = pdf.tobytes()
    documents = Documents(original)
    rows = data["report"]["positions"]
    rows[0]["document"].update(
        document_type="passport",
        trust_status="trusted",
        sha256=sha256(original).hexdigest(),
        final_url="https://test.example/doc?token=secret",
    )
    for key, extra in [
        ("two", {}),
        ("three", {"document_type": "manual"}),
        ("four", {"redistribution_allowed": False}),
    ]:
        rows.append(
            {
                **rows[0],
                "document": {**rows[0]["document"], "source_id": "EQ-" + key, **extra},
            }
        )
    output = BytesIO()
    await ExportEquipmentBundle(documents).write_project_bundle(
        data, output, project_pdf=original, review_revision=review
    )
    with ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["review_revision"] == review and manifest["revision"] == 8
        assert archive.read("report.pdf") == original
        files = [
            name
            for name in archive.namelist()
            if name.startswith("passports/") and name.endswith(".pdf")
        ]
        assert len(files) == 1 and archive.read(files[0]) == original
        assert documents.calls == ["EQ-used"]
        assert [row["file"] for row in manifest["documents"]] == [
            files[0],
            files[0],
            None,
            None,
        ]
        assert "secret" not in json.dumps(manifest)
        with fitz.open(stream=archive.read("eq-report.pdf"), filetype="pdf") as table:
            assert "passports/" in "".join(page.get_text() for page in table)


@pytest.mark.parametrize(
    "case", ["incomplete", "cancelled", "running", "html", "wrong_sha", "limit"]
)
async def test_project_bundle_refuses_incomplete_or_corrupt_snapshot(case):
    """Сбой, HTML с расширением PDF и другая редакция не выдают готовый комплект."""
    data = proposal()
    if case in {"incomplete", "cancelled", "running"}:
        data["search"]["status"] = case
    documents = Documents(b"<html>" if case == "html" else b"%PDF-1.7 manufacturer")
    data["report"]["positions"][0]["document"].update(
        document_type="passport",
        trust_status="trusted",
        sha256="0" * 64
        if case == "wrong_sha"
        else sha256(documents.content).hexdigest(),
    )
    with pytest.raises(ReviewRequestError):
        await ExportEquipmentBundle(
            documents, max_bytes=1 if case == "limit" else 10**7
        ).write_project_bundle(data, BytesIO(), project_pdf=b"%PDF-report")


@pytest.mark.parametrize(
    "difference",
    [
        {"model": "ВСКМ 90-40"},
        {"variant": "С"},
        {"article": "01"},
        {"manufacturer": "Другой"},
        {"occurrences": [{"link_status": "candidate"}]},
    ],
)
async def test_passport_never_applies_to_adjacent_variant_or_weak_occurrence(
    difference,
):
    """Даже при exact_match старая запись с конфликтом исполнения не даёт файл."""
    data = proposal()
    row = data["report"]["positions"][0]
    row["document"].update(
        document_type="passport",
        trust_status="trusted",
        manufacturer="Завод",
        model="ВСКМ 90-20",
        variant="А",
        article="001",
    )
    row.update(difference)
    data["report"]["positions"] = [row]
    output = BytesIO()
    documents = Documents(b"%PDF-1.7 manufacturer")
    await ExportEquipmentBundle(documents).write_project_bundle(
        data, output, project_pdf=b"%PDF-report"
    )
    with ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert (
            manifest["positions"][0]["document"]["file_status"] == "identity_uncertain"
        )
        assert not documents.calls and not manifest["documents"]


async def test_partial_bundle_only_for_finished_search_without_processing_error():
    """Ненайденный паспорт не закрывает доступ к уже проверенным, но виден в PDF и JSON."""
    data = proposal()
    data["search"].update(
        status="incomplete",
        warning="",
        identities=[{}, {}],
        results=[{"status": "found"}, {"status": "not_found"}],
    )
    data["report"]["positions"][1].pop("document")
    data["report"]["positions"][0]["document"].update(
        document_type="passport", trust_status="trusted"
    )
    exporter = ExportEquipmentBundle(Documents(b"%PDF-1.7 manufacturer"))
    output = BytesIO()
    await exporter.write_project_bundle(data, output, project_pdf=b"%PDF-report")
    with ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert (
            manifest["bundle_status"] == "partial"
            and manifest["search_status"] == "incomplete"
        )
        assert len(manifest["positions"]) == 2 and len(manifest["documents"]) == 1
        with fitz.open(stream=archive.read("eq-report.pdf"), filetype="pdf") as table:
            assert "Неполная проверка" in table[0].get_text()
    for patch in (
        {"warning": "Ошибка обработки порции оборудования."},
        {"results": [{"status": "found"}]},
        {"status": "running"},
        {"status": "cancelled"},
    ):
        with pytest.raises(ReviewRequestError):
            await exporter.write_project_bundle(
                {**data, "search": {**data["search"], **patch}},
                BytesIO(),
                project_pdf=b"%PDF-report",
            )
