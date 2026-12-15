# tests/functional/test_stabilization_evidence.py

"""Парные проверки чтения, инженерного основания, истории поиска и обеих редакций отчёта."""

from dataclasses import asdict, replace
from uuid import UUID

import fitz
import pytest
from pdrd_analysis_service.application.engineering_program import (
    program_findings,
    verified_programmatic_check,
)
from pdrd_analysis_service.application.finding_norms import record_review
from pdrd_analysis_service.application.sheet_evidence import (
    cell_questions,
    verified_note_question,
)
from pdrd_analysis_service.application.use_cases.document_context import (
    DocumentPage,
    _page_continuation,
    document_engineering_report,
)
from pdrd_analysis_service.application.use_cases.finalization import (
    FinalizeFindings,
    _complete_comment,
)
from pdrd_analysis_service.domain.analysis import FindingDraft, NormativeSource
from pdrd_api_gateway.application.normative_display import normative_display
from pdrd_api_gateway.application.ports.reviewed_pdf import (
    ReviewedPdfFinding,
    ReviewedPdfManifest,
)
from pdrd_api_gateway.application.report_evidence import (
    display_addresses,
    report_summary,
)
from pdrd_api_gateway.application.use_cases.get_analysis_annotated_pdf import (
    GetAnalysisAnnotatedPdf,
)
from pdrd_api_gateway.application.use_cases.reviewed_pdf_payload import reviewed_payload
from pdrd_document_service.infrastructure.pdf.native_text import native_text
from pdrd_knowledge_service.domain.normative_references import (
    clause_candidates,
    topic_words,
)

from tests.functional.test_addressed_reading import _check, _sheet, _zone


def _program(*texts):
    pages = tuple(DocumentPage(n, text, "", ()) for n, text in enumerate(texts, 1))
    return program_findings(document_engineering_report(pages, "fixture"))


def _draft(comment):
    return FindingDraft(
        "a",
        7,
        "text",
        "other",
        "warning",
        "needs_review",
        comment,
        "",
        "",
        0.8,
        (),
        "",
        (),
        "",
    )


@pytest.mark.parametrize("extra", ["", " дата"])
def test_vertical_margin_and_word_in_paragraph(extra):
    """Рамка остаётся в тексте, а настоящее включение в строку не исчезает."""
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_font(fontname="F", fontbuffer=fitz.Font("cjk").buffer)
        for point, text, angle in [
            ((27, 500), "Подп. и дата", 90),
            ((91, 489), "Два" + extra + " ввода", 0),
        ]:
            page.insert_text(
                point,
                text,
                rotate=angle,
                fontname="F",
            )
        raw = native_text(page, separate_frame=True)
        before, sep, frame = raw.partition("[Рамка листа]")
        assert sep and "Дата".lower() in frame.lower()
        assert ("дата" in before) == bool(extra)
        sheet = _sheet(_zone("body", before), _zone("margin", frame))
        reason = _check(sheet, "Лишнее слово «дата»", ("p7r1", "ввода"))
        assert reason == (None if extra else "margin_not_paragraph")


@pytest.mark.parametrize(
    "unit,expected",
    [("Время, часов", "fractional_hours_not_volume"), ("Запас, м³", None)],
)
def test_fractional_time_is_not_volume(unit, expected):
    """Решение зависит от заголовка, а не величины числа."""
    sheet = _sheet(_zone("table", "0,0025", header=unit))
    assert (
        _check(sheet, "Вместо времени дан малый объём", ("p7r1", "0,0025")) == expected
    )
    assert (
        _check(sheet, "По формуле время не сходится с объёмом", ("p7r1", "0,0025"))
        is None
    )


def test_note_number_must_be_bracketed_by_actual_definitions():
    """Соседние определения подтверждают разрыв, чужой текст не приписывается пропуску."""
    refs = _zone("table", "(6)", header="Прим.", table_id="t")
    zones = [refs, _zone("body", "(5) - режим"), _zone("note", "(7) - мощность")]
    (q,) = cell_questions(_sheet(*zones))
    assert "(6)" in q["comment"] and "мощность" not in q["comment"]
    assert not list(cell_questions(_sheet(*zones, _zone("note", "(6) - место"))))
    origin = {"origin": "cell_comparison", "observations": q["observations"]}
    draft = replace(_draft(q["comment"]), origin_assertions=(origin,))
    assert verified_note_question(draft)
    assert not verified_note_question(replace(draft, status="confirmed"))


def test_next_physical_page_and_true_break():
    """Проверяет продолжение за штампом, пропущенный лист и настоящий обрыв."""
    phrase = "С учётом объёма и необходимости исключения"
    d = replace(_draft(f"Абзац обрывается на «{phrase}»."), status="confirmed")
    text = phrase + "\nЛист\nПР-11 9\nИзм. №док Подп. Дата\n[Рамка листа]\nИнв."
    cont = "Лист 8\nнеобоснованного увеличения мощности выбран иной режим."
    assert _page_continuation(d, {7: text, 8: cont}).status == "hypothesis"
    assert _page_continuation(d, {7: text, 9: cont}).status == "needs_review"
    assert _page_continuation(d, {7: text, 8: "Глава 5. Другие системы."}) == d
    cell = replace(
        _draft("Примечание обрывается на «дважды в сутки в»."),
        evidence="Сравнить «дважды в сутки в течение часа».",
    )
    assert (
        _page_continuation(cell, {7: "дважды в сутки в", 8: "8\nтечение часа"}).status
        == "hypothesis"
    )
    assert (
        _page_continuation(cell, {7: "дважды в сутки в", 8: "другом разделе."}) == cell
    )


def test_cited_year_comparison_is_checked_against_both_pages():
    """Вопрос модели об одной пропущенной дате снимается только для той же нормы и темы."""
    d = _draft(
        "В примечании «п.3.7 СП55.11111.2024», ранее «п. 3.7 СП 55.11111» без года. Уточнить редакцию."
    )
    short = "По п. 3.7 СП 55.11111 резервная подпитка принята."
    full = "По п.3.7 СП55.11111.2024 резервная подпитка предусмотрена."
    texts = {6: short, 7: full}
    result = _page_continuation(d, texts)
    assert result.status == "hypothesis" and result.origin_assertions[-1]["pages"] == [
        6,
        7,
    ]
    for other in (
        {6: short, 8: full},
        {6: short, 7: full.replace("3.7", "3.8")},
        {6: short, 7: full.replace("резервная подпитка", "запасная установка")},
        {**texts, 11: "См. СП 55.11111.2020"},
        {6: short, 7: "[Рамка листа]" + full},
    ):
        assert _page_continuation(d, other) == d
    for protected in (
        replace(d, status="confirmed"),
        replace(d, normative_source_ids=("N1",)),
        replace(d, comment=d.comment + " Редакция отменена."),
        replace(d, comment=d.comment.replace("2024", "2023")),
    ):
        assert _page_continuation(protected, texts) == protected


def test_reference_requires_same_subject_and_point():
    """Совпадения номера документа недостаточно для снятия вопроса."""
    first = "Согласно п. 3.7 СП 55.11111 аварийная подпитка принимается по расчёту."
    second = "(9) - по п.3.7 СП55.11111.2024 аварийная подпитка предусмотрена."
    assert not _program(first, second)
    for text in (
        second.replace("3.7", "3.1"),
        second.replace("аварийная подпитка", "запасная установка"),
    ):
        assert any("55.11111" in f.comment for f in _program(first, text))
    refs = _program("Применён СП 71.15151.", "Применён СП\n71.15151.")
    assert len(refs) == 1 and verified_programmatic_check(refs[0])
    assert {x["page"] for x in refs[0].evidence_locations} == {1, 2}


_STORAGE = (
    "Проектом предусматривается установка трех резервуаров "
    "противопожарного запаса воды, объемом 80 м3, 80 м3, 40 м3."
)
_GROUP = "Для противопожарного водоснабжения предусмотрен состав резервуаров запаса воды 2×80 + 1×40 м³."


def test_storage_identity_preserves_composition_scope_and_observations():
    """Одинаковый итог другой группы не является доказательством идентичности."""

    def storage(*texts):
        return [f for f in _program(*texts) if "резервуаров" in f.normative_query]

    (one,) = storage(_GROUP, _STORAGE)
    assert verified_programmatic_check(one)
    assert {x["page"] for x in one.evidence_locations} == {1, 2}
    assert len(storage(_GROUP, _GROUP.replace("2×80 + 1×40", "2×60 + 1×80"))) == 2
    assert len(storage("Для сети В4 " + _GROUP, "Для сети В6 " + _GROUP)) == 2


def _candidate():
    """Адресная выдача Knowledge без токенов актуальности и без подсказки ID замечания."""
    doc = str(UUID(int=51))
    row = {
        "point_id": "pt",
        "source_text": "Объём пожарных резервуаров определяется по продолжительности тушения.",
        "clause": "9.7",
        "document_code": "СП 11.12345.2024",
        "edition": "2024",
        "document_id": doc,
        "source_file": "Учебный СП.pdf",
        "source_sha256": "a" * 64,
        "page": 12,
        "generation_id": "g",
        "requirement_id": "N-r",
    }
    point = clause_candidates([row], "test")[row["document_code"], row["clause"]][0]
    return NormativeSource(
        "NQ1",
        point.point_id,
        point.score,
        source_path=None,
        chunk_index=None,
        **point.payload,
    )


def _review(src, *, disabled=False, failed=False):
    (f,) = _program(_STORAGE)
    scope = {
        "section_id": "test",
        "document_ids": [str(UUID(int=51))],
        "generation_ids": {str(UUID(int=51)): "g"},
    }
    return asdict(
        record_review(
            FinalizeFindings._fallback(f),
            f,
            {f.finding_id: src},
            None if disabled else scope,
            incomplete=failed,
        )
    )


def test_grouped_lookup_to_api_auto_and_review_without_promoting_candidate():
    """Карточка определяется фактом, статусом и адресом. Согласованный текст инженера первичен."""
    source = _candidate()
    item = _review([source, source])
    assert not item["basis_sources"] and item["status"] == "needs_review"
    result = {"findings": [item, {**item, "status": "hypothesis"}]}
    compact = report_summary(result)
    assert "1 из 1" in compact["normative_summary"]
    display = compact["findings"][0]["normative_review"]
    assert display["state"] == "possible" and len(display["references"]) == 1
    assert not report_summary(result, can_link=False)["findings"][0][
        "normative_review"
    ]["references"][0]["document_id"]
    uid = UUID(int=1)
    url = "https://pdrd.test"
    _, auto = GetAnalysisAnnotatedPdf._build_export_payload(
        job_id=uid,
        result=result,
        visualization={},
        source_mode="pdf_only",
        pdf_file_name="a.pdf",
        cad_file_name=None,
        public_origin=url,
    )
    row = ReviewedPdfFinding(
        1,
        item["finding_id"],
        item["page"],
        "vlm",
        "wise",
        item["comment"],
        "",
        (),
        None,
    )
    manifest = ReviewedPdfManifest(uid, uid, "a.pdf", "a" * 64, 1, "b" * 64, (row,))
    _, reviewed = reviewed_payload(manifest, public_origin=url, result=result)
    for report in (auto, reviewed):
        (field,) = (
            x for x in report.findings[0].fields if x.label == "Возможное основание"
        )
        assert field.href.endswith("/content#page=12") and "п. 9.7" in field.value
        assert "не подтверждена" in field.value
    _, edited = reviewed_payload(
        replace(manifest, findings=(replace(row, text="Иное решение"),)),
        public_origin=url,
        result=result,
    )
    assert not any(x.href for x in edited.findings[0].fields)


def test_history_distinguishes_missing_empty_failed_rejected_and_legacy():
    """Пустой ответ, ошибка, пропуск, внутренняя проверка и отсутствие истории различны."""
    source = _candidate()
    assert normative_display(_review([]))["state"] == "not_found"
    assert normative_display(_review([], failed=True))["state"] == "incomplete"
    assert normative_display(_review([], disabled=True))["state"] == "not_run"
    assert normative_display({"category": "normative_control"})["state"] == "unknown"
    assert normative_display({"category": "document_consistency"}) is None
    for bad in (
        replace(source, section_id="other"),
        replace(source, text="Покрытие кровли"),
        replace(
            source,
            atomic_requirement={**source.atomic_requirement, "generation_id": "old"},
        ),
        replace(
            source,
            atomic_requirement={
                **source.atomic_requirement,
                "normative_status": {"edition_status": "withdrawn"},
            },
        ),
    ):
        assert normative_display(_review([bad]))["state"] == "not_found"
    for partial in ({}, {"text": "Фрагмент"}, {"source_file": "Без адреса.pdf"}):
        item = {"basis_sources": [None, partial], "normative_sources": [asdict(source)]}
        refs = normative_display(item)["references"]
        assert len(refs) == 1 and refs[0]["document_id"] == source.document_id
        assert (
            "9.7" in normative_display(item, can_link=False)["references"][0]["value"]
        )
    assert (
        topic_words(
            "Найти применимое требование и его исключения.\nобъект\nРасход воды"
        )
        == "Расход воды"
    )


def test_presentation_never_changes_original_record_or_foreign_brand():
    """Оборванный вывод не вытесняет завершённое предложение и не ломает марку."""
    item = _draft("Уточнить марку AirFlow-12 в заказной спецификации. См. ссылка (")
    assert _complete_comment(item).comment.endswith("спецификации.")
    assert (
        display_addresses("стр. 24–стр. 24. Всего:: 2 шт.") == "стр. 24. Всего: 2 шт."
    )
    assert (
        display_addresses("Покрытие Unfinished Metal 01")
        == "Покрытие Unfinished Metal 01"
    )


def test_frequency_does_not_imply_duration_but_preserves_real_disagreements():
    """Для сравнения длительностей нужна вторая длительность или проверяемый расчёт."""
    sheet = _sheet(
        _zone("table", "0,005", header="Часов работы за сутки", row_id="a"),
        _zone("table", "2 раза в смену", header="Режим", row_id="a"),
    )
    cells = (("p7r1", "0,005"), ("p7r2", "2 раза в смену"))
    claim = "0,005 ч (18 секунд) не согласуется с режимом 2 раза в смену."
    assert _check(sheet, claim, *cells) == "duration_is_not_frequency"
    assert _check(sheet, claim.replace("18", "36"), *cells) is None
    assert (
        _check(sheet, claim + " Длительность одного цикла — 18 секунд.", *cells) is None
    )
    assert _check(sheet, claim, *cells, normative_source_ids=["N1"]) is None
