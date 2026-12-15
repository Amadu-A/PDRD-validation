# tests/functional/test_volume_evidence_export.py

"""Сквозной регресс вопроса о составе тома для двух независимых редакций PDF."""

import json
from dataclasses import asdict
from uuid import UUID

import fitz
import pytest
from pdrd_analysis_service.application.use_cases.document_context import (
    merge_cross_page_findings,
)
from pdrd_api_gateway.application.ports.reviewed_pdf import (
    AnalysisBoundingBox,
    ReviewedPdfEvidenceLocation,
    ReviewedPdfFinding,
    ReviewedPdfManifest,
)
from pdrd_api_gateway.application.report_evidence import (
    evidence_details,
    report_summary,
)
from pdrd_api_gateway.application.use_cases.get_analysis_annotated_pdf import (
    GetAnalysisAnnotatedPdf,
)
from pdrd_api_gateway.application.use_cases.reviewed_pdf_payload import reviewed_payload
from pdrd_document_service.application.ports.pdf_annotation import PdfTextReport
from pdrd_document_service.infrastructure.pdf.annotator import PyMuPdfAnnotationWriter

from tests.functional.test_native_document_quality import volume_stamps


@pytest.mark.parametrize("reviewed", [False, True])
def test_one_complete_question_and_round_trip_to_every_stamp(reviewed):
    """Вопрос один. Все 22 листа и переходы по исходным областям доступны в обе стороны."""
    raw = volume_stamps(22)
    merged = merge_cross_page_findings(page_findings={}, cross_findings=raw)
    (item,) = [r for rows in merged.values() for r in rows]
    f = asdict(item)
    f = json.loads(json.dumps(f))
    pages = range(2, 24)
    box = {"x_min": 100, "y_min": 910, "x_max": 450, "y_max": 922}
    visual = [
        {
            "page_number": n,
            "locations": [
                {
                    "finding_id": f["finding_id"],
                    "status": "located",
                    "regions": [dict(bbox=box, **box)],
                }
            ],
        }
        for n in pages
    ]
    uid = UUID(int=1)
    # Скрытые в автоматическом PDF гипотезы не сдвигают исходный номер карточки.
    hypotheses = [
        {"finding_id": f"h-{i}", "page": 2, "status": "hypothesis"} for i in range(26)
    ]
    ann, report = GetAnalysisAnnotatedPdf._build_export_payload(
        job_id=uid,
        result={"status": "completed", "findings": [*hypotheses, f]},
        visualization={"pages": visual},
        source_mode="pdf_only",
        pdf_file_name="test.pdf",
        cad_file_name=None,
    )
    src = fitz.open()
    for n in range(1, 24):
        page = src.new_page()
        page.insert_text((60, 773), "392/117-5 - TEST   /   " + str(n))
    pdf = src.tobytes()
    r = AnalysisBoundingBox(**box)
    row = ReviewedPdfFinding(
        27,
        f["finding_id"],
        f["page"],
        "vlm",
        "wise",
        f["comment"],
        "",
        (r,),
        None,
        tuple(ReviewedPdfEvidenceLocation(n, (r,)) for n in pages if n != f["page"]),
        tuple(x["evidence_text"] for x in f["document_context_basis_sources"]),
        (),
        ("D",),
    )
    review = reviewed_payload(
        ReviewedPdfManifest(uid, uid, "test.pdf", "a" * 64, 1, "b" * 64, (row,))
    )
    src.close()
    view = report_summary({"findings": [f]})["findings"][0]
    assert "origin_assertions" not in view and "evidence" not in view
    assert len(view["comment"]) < 600 and view["evidence_index"] == 0
    assert "правило" in view["conclusion_origin"]
    details = evidence_details(f)
    assert {row["page"] for row in details["locations"]} == set(pages)
    assert all("Строка комплекта" not in row["text"] for row in details["locations"])
    assert len(details["locations"]) == 46
    assert sum(bool(row["text"]) for row in details["locations"]) == 23
    assert (
        len(
            {
                (row.get("document_id"), row.get("scope"), row["text"])
                for row in details["locations"]
                if row["text"]
            }
        )
        == 2
    )
    aa, rr = review if reviewed else (ann, report)
    assert len(rr.findings) == 1 and rr.findings[0].title.startswith("№27 ")
    assert len(aa) == 22 and {x.number for x in aa} == {27}
    rr = PdfTextReport(
        **{
            k: getattr(rr, k)
            for k in ("title", "metadata", "summary", "findings", "limitations")
        }
    )
    data = PyMuPdfAnnotationWriter().build(content=pdf, annotations=aa, report=rr)
    with fitz.open(stream=data, filetype="pdf") as doc:
        assert len(doc) == 24
        assert {link["page"] + 1 for link in doc[23].get_links()} == set(pages)
        for n in pages:
            assert [link["page"] for link in doc[n - 1].get_links()] == [23]
        assert "Строка комплекта" not in doc[23].get_text()


def test_summary_never_mutates_old_review_ids_or_revisions():
    """Доступ к деталям сохраняет исходные поля, документ, редакцию и геометрию."""
    rows = [
        {
            "page": 3,
            "document_id": "a",
            "revision": n,
            "source_id": "D-1",
            "text": "10 мм",
            "visual_regions": [{"x_min": n}],
        }
        for n in [1, 2]
    ]
    original = {
        "finding_id": "previous",
        "origin_assertions": [],
        "document_context_basis_sources": rows,
        "evidence_locations": [
            {
                "source_id": "program-old",
                "page": 3,
                "text": "Повтор" * 1000,
                "visual_regions": [{"x_min": 1}],
            }
        ],
    }
    snapshot = json.dumps(original)
    view = report_summary({"findings": [original]})["findings"][0]
    detail = evidence_details(original)
    assert view["finding_id"] == detail["finding_id"] == "previous"
    assert detail["locations"][:2] == rows and detail["locations"][-1]["text"] == ""
    assert json.dumps(original) == snapshot
