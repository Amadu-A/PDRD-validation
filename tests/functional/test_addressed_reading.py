# tests/functional/test_addressed_reading.py

"""Парные проверки чтения листа, программной проверки и доступных для показа номеров."""

import fitz
import pytest
from pdrd_analysis_service.application.use_cases.duplicate_positions import (
    repeated_standalone_positions,
)
from pdrd_api_gateway.application.report_evidence import report_summary


def test_stamp_date_and_two_independent_positions():
    """Даты подписания не создают нарушения. Код в двух местах схемы проверяется."""
    text = "Схема\n1.2.34\n1.2.34\nПодпись Дата\nИванов  08.09.26\nПетров  08.09.26"
    assert repeated_standalone_positions(text, page_type="scheme") == (("1.2.34", 2),)


def test_numbers_skip_hidden_rows_without_changing_id():
    """Индекс запроса подробностей остаётся адресом массива, номер относится к выдаче."""
    items = [
        {"finding_id": str(i), "status": s}
        for i, s in enumerate(("needs_review", "hypothesis", "confirmed"))
    ]
    view = report_summary({"findings": items})["findings"]
    assert [
        (r["finding_id"], r["evidence_index"], r.get("display_number")) for r in view
    ] == [("0", 0, 1), ("1", 1, None), ("2", 2, 2)]


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_projection_with_nonzero_cropbox(rotation):
    """Физическая координата обратима при наклонённом листе с полями."""
    from pdrd_document_service.infrastructure.pdf.sheet_reading import geometry

    with fitz.open() as pdf:
        page = pdf.new_page(width=511, height=367)
        page.set_cropbox(fitz.Rect(23, 11, 490, 320))
        page.set_rotation(rotation)
        g = geometry(page)
        m = fitz.Matrix(*g["page_to_normal"])
        back = fitz.Matrix(*g["normal_to_page"])
        for point in (fitz.Point(1, 2), fitz.Point(466, 308), fitz.Point(201, 73)):
            v = point * m
            assert 0 <= v.x <= 1000 and 0 <= v.y <= 1000
            assert abs(v * back - point) * 4 < 1


@pytest.mark.parametrize("exponent,expected", [(True, "м³"), (False, "м")])
def test_only_real_superscript_changes_unit(exponent, expected):
    """Наличие индекса определяется только глифами в границах одной ячейки."""
    from pdrd_document_service.infrastructure.pdf.sheet_reading import cell_value

    letters = [((15, 100, 26, 112), "м")]
    if exponent:
        letters.append(((26, 93, 35, 108), "3"))
    assert cell_value(letters) == expected
    assert cell_value([((10, 90, 18, 102), "м"), ((24, 90, 30, 102), "3")]) == "м 3"


def _zone(kind, text, **properties):
    return {
        "kind": kind,
        "text": text,
        "original": text,
        "bbox": {"x_min": 7, "y_min": 8, "x_max": 20, "y_max": 30},
        "quality": "read",
        **properties,
    }


def _sheet(*zones):
    from pdrd_analysis_service.application.sheet import Sheet

    return Sheet(
        {"page_number": 7, "page_id": "test-p7", "regions": zones}, "test", None
    )


def _check(sheet, comment, *values, **fields):
    from pdrd_analysis_service.application.sheet import current_sheet
    from pdrd_analysis_service.application.sheet_evidence import check_observations

    token = current_sheet.set(sheet)
    try:
        candidate = {
            "comment": comment,
            "observations": [{"address": a, "quote": q} for a, q in values],
            **fields,
        }
        return check_observations(candidate)
    finally:
        current_sheet.reset(token)


def test_wrong_page_fabricated_quote_missing_comparison_and_legal_glyph():
    """Внешнее сходство фраз не заменяет второе наблюдение и не запрещает иностранные символы."""
    sheet = _sheet(_zone("body", "Датчик 型1"), _zone("body", "Датчик 型2"))
    observation = ("p7r1", "型1")
    assert _check(sheet, "Название", ("p6r1", "型1")) == "unknown_sheet_address"
    assert _check(sheet, "Название", ("p7r1", "型2")) == "unverified_sheet_quote"
    assert _check(sheet, "旱", observation) == "unknown_glyph"
    assert (
        _check(sheet, "型1", observation, claim_type="contradiction")
        == "missing_comparison_side"
    )
    assert (
        _check(
            sheet,
            "型1 или 型2",
            observation,
            ("p7r2", "型2"),
            claim_type="contradiction",
        )
        is None
    )


def test_margin_cannot_enter_paragraph_but_real_insertion_survives():
    """Одинаковое слово сбоку от абзаца и непосредственно в нём имеет разный смысл."""
    margin = _zone("margin", "Взам. инв. №")
    assert (
        _check(_sheet(margin), "Взам. в абзаце", ("p7r1", "Взам."))
        == "margin_not_paragraph"
    )
    sheet = _sheet(margin, _zone("body", "Длина Взам. сети"))
    assert _check(sheet, "Взам. в абзаце", ("p7r2", "Взам.")) is None


@pytest.mark.parametrize("value", ["ГОСТ 9001-89", "Сеть холодного водоснабжения"])
def test_repeat_needs_one_real_cell(value):
    """Два соседних столбца допустимы, повтор внутри ячейки требует проверки."""
    from pdrd_analysis_service.application.sheet_evidence import cell_questions

    one = _zone("table", value, row_id="r", column_id=0)
    two = {**one, "column_id": 1}
    separate = _sheet(one, two)
    assert not list(cell_questions(separate))
    assert (
        _check(
            separate,
            "Троекратный повтор в наименовании",
            ("p7r1", value),
            ("p7r2", value),
        )
        == "no_repeat_within_cell"
    )
    repeated = _sheet({**one, "text": " ".join([value] * 3)}, two)
    (candidate,) = cell_questions(repeated)
    assert candidate["observations"][0]["address"] == "p7r1"
    assert _check(repeated, candidate["comment"], ("p7r1", value)) is None


def test_unit_question_requires_different_readings_and_same_product():
    """Одинаковую марку сравниваем в одной таблице с сохранением единиц и позиции."""
    from pdrd_analysis_service.application.sheet_evidence import cell_questions

    def line(pos, unit, version="X1"):
        return [
            _zone(
                "specification",
                value,
                table_id="t",
                row_id=str(pos),
                column_id=i,
                header=header,
                unit=value if i == 3 else "",
            )
            for i, (header, value) in enumerate(
                [
                    ("Поз.", str(pos)),
                    ("Наименование", "Заполнитель"),
                    ("Тип", version),
                    ("Ед.", unit),
                ]
            )
        ]

    a = line(2, "м³")
    assert not list(cell_questions(_sheet(*a, *line(9, "м³"))))
    assert not list(cell_questions(_sheet(*a, *line(9, "м", "X2"))))
    (ask,) = cell_questions(_sheet(*a, *line(9, "м")))
    assert [r["quote"] for r in ask["observations"]] == ["м³", "м"]
    assert "поз. 2" in ask["comment"] and "поз. 9" in ask["comment"]


@pytest.mark.parametrize("original", ["В11", "В1-1", "В1-2", "В01"])
def test_actual_legend_change_requires_two_addresses(original):
    """Изменение реального обозначения не устраняется нормализацией цифр."""
    from pdrd_analysis_service.application.sheet_evidence import cell_questions

    plan = _zone("callout", original, object_id="line")
    same = _zone("legend", original, object_id="line")
    assert not list(cell_questions(_sheet(plan, same)))
    assert not list(
        cell_questions(_sheet(plan, {**same, "text": "В1", "object_id": "other"}))
    )
    (ask,) = cell_questions(_sheet(plan, {**same, "text": "В1"}))
    assert [(o["address"], o["quote"]) for o in ask["observations"]] == [
        ("p7r2", "В1"),
        ("p7r1", original),
    ]


def test_distinct_position_or_shared_reference():
    """Один и тот же номер в штампе, у двух разных объектов или у одного объекта."""
    from pdrd_analysis_service.application.sheet import current_sheet

    for other, expected in [("A", ()), ("B", (("12.09.26", 2),))]:
        sheet = _sheet(
            *[_zone("callout", "12.09.26", object_id=ref) for ref in ("A", other)],
            _zone("stamp", "12.09.26"),
        )
        token = current_sheet.set(sheet)
        try:
            assert (
                repeated_standalone_positions(
                    "Схема\n12.09.26\n12.09.26", page_type="scheme"
                )
                == expected
            )
        finally:
            current_sheet.reset(token)


@pytest.mark.parametrize("mixed", [False, True])
def test_scan_and_mixed_raster_have_native_resolution(mixed):
    """Размер маленького исходного растра известен независимо от размера листа."""
    from pdrd_document_service.infrastructure.pdf.sheet_reading import build_reading

    with fitz.open() as pdf:
        page = pdf.new_page(width=450, height=270)
        image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 45, 27), 0)
        image.clear_with(255)
        page.insert_image(page.rect, pixmap=image)
        if mixed:
            page.insert_text((100, 55), "DN100")
        item = build_reading(page, 3, "a" * 64)
        assert [(r["width"], r["height"]) for r in item["rasters"]] == [(45, 27)]
        assert bool(item["regions"]) == mixed
        from pdrd_analysis_service.application.sheet import (
            Sheet,
            current_sheet,
            page_input,
            reading_instruction,
        )

        token = current_sheet.set(Sheet(item, "overview", None))
        try:
            assert "45" in page_input("Исходный OCR")
            if not mixed:
                assert "Исходный OCR" in page_input("Исходный OCR")
                assert "observations" not in reading_instruction(check=True)
        finally:
            current_sheet.reset(token)


def test_real_pdf_grid_has_distinct_columns_and_reusable_original():
    """Границы рисуются линиями PDF, а не имитируются пробелами."""
    from hashlib import sha256

    from pdrd_document_service.infrastructure.pdf.sheet_cache import SheetCache

    with fitz.open() as pdf:
        page = pdf.new_page(width=480, height=300)
        for x in (100, 200, 300):
            page.draw_line((x, 30), (x, 130))
        for y in (30, 80, 130):
            page.draw_line((100, y), (300, y))
        for x in (112, 212):
            page.insert_text((x, 108), "ISO 1234")
        content = pdf.tobytes()
        png = page.get_pixmap().tobytes()
        cache = SheetCache()
        key = sha256(
            cache.store(content, sha256(content).hexdigest(), page, 1, png)
        ).hexdigest()
        assert cache.lookup(key, 2) is None
        original, layout = cache.lookup(key, 1)
        assert original == content
        assert [(r["column_id"], r["text"]) for r in layout["regions"]] == [
            (0, "ISO 1234"),
            (1, "ISO 1234"),
        ]
        small = SheetCache(budget=1)
        small.store(content, sha256(content).hexdigest(), page, 1, png)
        assert small.lookup(key, 1) is None


def test_application_scopes_and_external_table_reference():
    """Название соседнего подраздела определяет условия, голой разницы номеров недостаточно."""
    section = "для объектов производственного назначения"
    other = "для объектов непроизводственного назначения"
    a, b = ("p7r2", "таблице 8"), ("p7r4", "таблице 6")

    def pair(header):
        return _sheet(
            _zone("body", section),
            _zone("body", a[1]),
            _zone("body", header),
            _zone("body", b[1]),
        )

    comment = "Расходятся ссылки на таблицы 8 и 6."
    assert _check(pair(other), comment, a, b) == "different_subsections"
    assert _check(pair(section), comment, a, b) is None
    assert (
        _check(
            pair(section),
            "Есть ссылка на таблицу 8, но она на данном листе отсутствует",
            a,
        )
        == "reference_need_not_be_on_same_page"
    )


def test_water_supply_name_contradiction_retains_fire_water_quote():
    """Прямую фразу о противопожарном водопроводе учитываем рядом с обычным названием системы."""
    from pdrd_analysis_service.domain.document_context import normalized_value
    from pdrd_analysis_service.domain.engineering_facts import explicit_system_purposes

    facts = explicit_system_purposes(
        "Сеть водоотведения В7. Противопожарный  водопровод В7. Сеть водоснабжения В7-03."
    )
    assert {f.identifier for f in facts} == {"В7", "В7-03"}
    assert {normalized_value(f)[1] for f in facts if f.identifier == "В7"} == {
        "water_supply",
        "water_disposal",
    }
    assert any("Противопожарный водопровод В7" in f.evidence_text for f in facts)
    assert {normalized_value(f)[1] for f in facts[1:]} == {"water_supply"}


def test_shx_codes_and_compound_stamp_are_not_drawing_defects():
    """Управляющие коды распознаются только в SHX, повторная подпись штампа неоднозначна."""
    from pdrd_document_service.infrastructure.pdf.sheet_reading import build_reading

    with fitz.open() as pdf:
        page = pdf.new_page(width=400, height=200)
        page.insert_text((100, 55), "%%C90")
        rows = build_reading(
            page,
            1,
            "f" * 64,
            spans=[
                {"visual_bbox": (190, 55, 240, 64), "text": "%%C90"},
                {"visual_bbox": (255, 176, 336, 185), "text": "АБВ.12-06АБВ.12-06"},
            ],
        )["regions"]
        assert rows[0]["text"] == "%%C90"
        assert rows[1]["text"] == "Ø90" and rows[1]["original"] == "%%C90"
        assert rows[-1]["kind"] == "stamp" and rows[-1]["quality"] == "uncertain"


@pytest.mark.asyncio
async def test_two_snapshots_do_not_share_readings():
    """Одинаковый номер листа и разные версии документа не смешивают координаты и промпты."""
    import asyncio

    from pdrd_analysis_service.application.prompt_catalog import (
        instruction,
        use_prompt_snapshot,
    )
    from pdrd_analysis_service.application.sheet import current_sheet, use_sheet

    async def session(marker):
        revision = marker * 64
        page_id = f"{revision[:16]}-p2"

        class Reader:
            async def read(self, digest, page, regions):
                return {
                    "schema": "pdrd.sheet.v1",
                    "page_number": 2,
                    "page_id": page_id,
                    "revision": revision,
                    "regions": [_zone("body", marker)],
                }

        image = b"tEXtPDRD-Sheet\x00v1/" + page_id.encode()
        with use_prompt_snapshot({"graphics.legend": marker}):
            async with use_sheet(Reader(), image, 2) as sheet:
                await asyncio.sleep(0)
                assert instruction("graphics.legend") == marker
                assert current_sheet.get() is sheet
                assert sheet.addresses["p2r1"]["text"] == marker
            async with use_sheet(Reader(), image, 3) as missing:
                assert missing is None

    await asyncio.gather(session("a"), session("b"))
    assert current_sheet.get() is None


def test_sent_request_probe_is_scoped_and_headers_are_not_recorded():
    """Без явного выбора страницы в диагностику нельзя передавать её байты и текст."""
    import httpx
    from pdrd_analysis_service.infrastructure.input_probe import (
        capture_response,
        observe_requests,
    )

    sent = httpx.Request(
        "POST",
        "http://test",
        headers={"Authorization": "SECRET"},
        json={
            "messages": [{"content": "закрытый текст"}],
            "model": "test",
            "max_tokens": 800,
        },
    )
    response = httpx.Response(
        200, request=sent, json={"choices": [{"finish_reason": "stop"}]}
    )
    events = []

    def invoke():
        capture_response(
            response,
            stage="page_understanding:9",
            attempt=1,
            estimate=14,
            counted=10,
            limit=2000,
        )

    invoke()
    with observe_requests(lambda *args: events.append(args), pages=[2]):
        invoke()
    invoke()
    assert len(events) == 1
    assert events[0][1:] == (None, ())
    assert events[0][0]["finish_reason"] == "stop"
    assert "SECRET" not in repr(events) and "закрытый текст" not in repr(events)


def test_previous_export_is_removed_before_all_page_readers():
    """Старый ответ не попадает в текст, слова, карту и обзор. Подпись SHX сохраняется."""
    from hashlib import sha256

    from pdrd_document_service.infrastructure.pdf.pymupdf import PyMuPdfReader
    from pdrd_document_service.infrastructure.pdf.sheet_cache import SheetCache

    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((32, 66), "PROJECT")
        mark = page.add_freetext_annot((40, 90, 280, 130), "OLDANSWER")
        mark.set_info(subject="PDRD Validation")
        mark.update()
        shx = page.add_text_annot((40, 190), "M-17")
        shx.set_info(title="AutoCAD SHX Text")
        shx.update()
        payload = pdf.tobytes()
    cache = SheetCache()
    sheet = (
        PyMuPdfReader(render_max_side=830, text_limit=10000, sheets=cache)
        .extract(payload, selected_pages=(1,))
        .pages[0]
    )
    assert "OLDANSWER" not in sheet.text and "PROJECT" in sheet.text
    assert sheet.text.count("M-17") == 1
    assert all("OLDANSWER" not in word.text for word in sheet.text_words)
    original, layout = cache.lookup(sha256(sheet.rendered_png).hexdigest(), 1)
    assert payload == original
    assert "OLDANSWER" not in str(layout)
    assert [r["text"] for r in layout["regions"] if r["source"] == "shx"] == ["M-17"]


@pytest.mark.parametrize(
    "reason",
    [
        "используется для двух разных элементов",
        "присвоено двум разным элементам",
        "встречается трижды на схеме для разных элементов",
    ],
)
def test_one_collision_keeps_both_labels_and_independent_claim(reason):
    """Различные описания коллизии не удваивают её и не поглощают ошибку материала."""
    from pdrd_analysis_service.application.sheet import current_sheet
    from pdrd_analysis_service.application.use_cases.common import (
        ViolationCandidateSelection,
    )
    from pdrd_analysis_service.application.use_cases.duplicate_positions import (
        recover_duplicate_positions,
    )

    tag = "2.3.8"
    left = _zone("callout", tag)
    right = _zone("callout", tag)
    right["bbox"].update(x_min=25, x_max=36)
    token = current_sheet.set(_sheet(left, right))
    other = {"comment": f"Для позиции {tag} неверно указан материал."}
    try:
        result = recover_duplicate_positions(
            selection=ViolationCandidateSelection(
                candidates=({"comment": f"Обозначение {tag} {reason}."}, other),
                generated_count=2,
                source_indexes_by_candidate=((1,), (2,)),
            ),
            extracted_text="Схема",
            page_type="scheme",
            page_number=7,
        )
    finally:
        current_sheet.reset(token)
    collision, retained = result.selection.candidates
    assert retained == other and collision["__duplicate_position_tag"] == tag
    assert [r["x_min"] for r in collision["visual_regions"]] == [7, 25]
    assert result.selection.represented_count == 2 and not result.synthetic_count


@pytest.mark.parametrize("second", ["водоснабжения", "водоотведения"])
def test_unbound_legend_cannot_hide_or_create_purpose_conflict(second):
    """Безымянная подпись не доказывает спор и не меняет две точные цитаты."""
    from dataclasses import replace

    from pdrd_analysis_service.application.use_cases.document_context import (
        _purpose_evidence,
    )
    from pdrd_analysis_service.domain.document_context import (
        LocatedDocumentFact,
        discover_conflicts,
    )
    from pdrd_analysis_service.domain.engineering_facts import explicit_system_purposes

    texts = {
        1: "Сеть водоотведения В7",
        2: f"Сеть {second} В7",
        3: "Сеть водоснабжения",
    }
    facts = tuple(
        LocatedDocumentFact(i, 1, explicit_system_purposes(texts[i])[0]) for i in (1, 2)
    )
    weak = replace(
        facts[0].fact,
        evidence_text=texts[3],
        value_raw="водоснабжение",
        extraction_method="",
    )
    (group,) = discover_conflicts((*facts, LocatedDocumentFact(3, 1, weak)))
    checked = _purpose_evidence(group, texts)
    assert len(group.facts) == 3
    if second == "водоснабжения":
        assert checked.facts == facts
    else:
        assert checked == group


def test_only_auto_export_aligns_unique_specification_position():
    """Переносим рамку по позиции и названию, сохраняя ручную и неоднозначную геометрию."""
    from dataclasses import replace

    from pdrd_api_gateway.application.ports.analysis_pdf_export import (
        AnalysisPdfAnnotation,
    )
    from pdrd_api_gateway.application.ports.analysis_visualization import (
        AnalysisBoundingBox,
    )
    from pdrd_document_service.infrastructure.pdf.row_anchor import automatic_regions
    from pdrd_document_service.transport.http.schemas.pdf_annotation import (
        PdfFindingAnnotationRequest,
    )

    old = AnalysisBoundingBox(23, 150, 73, 180)
    a = AnalysisPdfAnnotation(
        1,
        "x",
        3,
        "Позиция 09, единица измерения",
        "Раствор",
        (old,),
        align_specification=True,
    )
    parsed = PdfFindingAnnotationRequest.model_validate(a.as_dict()).to_domain()
    area = {"x_min": 725, "y_min": 270, "x_max": 760, "y_max": 295}
    row = [
        _zone(
            "specification",
            "Раствор",
            header="Наименование",
            bbox={**area, "x_min": 10, "x_max": 260},
        ),
        _zone("specification", "м³", header="Ед.", unit="м³", bbox=area),
    ]
    cache = {"rows": {"09": [row]}}
    assert automatic_regions(None, parsed, cache)[0].x_min == 725
    for changes in (
        {"align_specification": False},
        {"callout_box": parsed.regions[0]},
        {"origin": "manual"},
        {"content": "Поддон"},
    ):
        assert (
            automatic_regions(None, replace(parsed, **changes), cache) == parsed.regions
        )
    cache["rows"]["09"].append(row)
    assert automatic_regions(None, parsed, cache) == parsed.regions


def test_review_does_not_splice_unrelated_lines_of_a_multi_line_source():
    """Переносы строк не превращают контекст соседнего элемента в доказательство."""
    from pdrd_api_gateway.application.report_evidence import reviewed_quotes

    quotes = reviewed_quotes(
        [
            "D-a, стр. 13: Фундамент\nподсыпка 150 мм",
            "D-b, стр. 14: Сеть В7 относится к водоснабжению",
        ],
        focus="Сверить название сети В7.",
    )
    assert "В7" in quotes and "150" not in quotes


def test_dense_page_markers_avoid_ink_and_keep_separate_numbers():
    """Локальный номер не перекрывает рисунок и соседнюю рамку."""
    import fitz
    from pdrd_document_service.infrastructure.pdf.annotator import _marker_spaces

    with fitz.open() as pdf:
        page = pdf.new_page()
        page.draw_rect((25, 95, 49, 115), fill=(0, 0, 0))
        boxes = [fitz.Rect(50, 100 + 30 * i, 90, 120 + 30 * i) for i in range(8)]
        labels = _marker_spaces(page, [(b,) for b in boxes])
        assert len(labels) == len(boxes)
        assert labels[id(boxes[0])].x0 > 90
        assert all(
            not label.intersects(box) for label in labels.values() for box in boxes
        )


@pytest.mark.parametrize(
    "second, expected",
    [
        ("повышения расхода принят дополнительный насос.", "hypothesis"),
        ("Повышения расхода насос не обеспечивает.", "needs_review"),
        ("", "needs_review"),
    ],
)
def test_continuation_requires_exact_end_and_adjacent_lowercase(second, expected):
    """Фраза перед штампом может продолжаться только на соседней физической странице."""
    from pdrd_analysis_service.application.use_cases.document_context import (
        _page_continuation,
    )
    from pdrd_analysis_service.domain.analysis import FindingDraft

    words = "С учётом необходимости исключения"
    item = FindingDraft(
        finding_id="p5-f1",
        page_type="text",
        normative_source_ids=(),
        basis="",
        basis_sources=(),
        experience_query="",
        page=5,
        status="needs_review",
        severity="warning",
        category="other",
        comment=f"Фраза обрывается на «{words}».",
        evidence=words,
        recommendation_draft="",
        confidence=0.7,
    )
    pages = {5: words + "\n123-КМ Стадия Лист 2", 6: second}
    assert _page_continuation(item, pages).status == expected
    assert _page_continuation(item, {5: words + ".", 6: second}) is item
    assert _page_continuation(item, {5: words, 7: second}) is item


@pytest.mark.parametrize(
    ("quotes", "comment", "reason"),
    [
        (
            ("Фитинг полимерный Ø75", "ГОСТ 1234-56"),
            "Стандарт устанавливает требования к стали.",
            "unverified_standard_scope",
        ),
        (
            ("Отм. 103,02", "Отм. ввода 101,12"),
            "Опечатка в высоте.",
            "elevation_points_require_verification",
        ),
        (
            ("Отм. ввода 103,02", "Отм. ввода 101,12"),
            "Предположительно опечатка в высоте.",
            None,
        ),
        (("Фитинг Ø75", "ГОСТ 1234-56"), "Проверить расхождение размеров.", None),
    ],
)
def test_review_does_not_invent_requirement_or_replacement(quotes, comment, reason):
    """Название ГОСТ не доказывает его содержание, а разные точки не обязаны совпадать."""
    from dataclasses import replace

    from pdrd_analysis_service.application.final_evidence import audit_final_findings
    from pdrd_analysis_service.application.use_cases.finalization import (
        FinalizeFindings,
    )
    from pdrd_analysis_service.domain.analysis import FindingDraft

    origin = {
        "origin": "vlm",
        "observations": [
            {"address": f"p3r{i + 1}", "quote": q} for i, q in enumerate(quotes)
        ],
    }
    item = FindingDraft(
        "local",
        3,
        "drawing",
        "other",
        "warning",
        "needs_review",
        comment,
        " / ".join(quotes),
        "Проверить.",
        0.93,
        (),
        "",
        (),
        "",
        origin_assertions=(origin,),
    )
    initial = FinalizeFindings._fallback(item)
    kept, rejected = audit_final_findings([initial], (item,))
    assert not rejected and len(kept) == 1
    final = kept[0]
    assert final.status == "needs_review" and final.finding_id == item.finding_id
    if reason:
        assert all(q in final.comment for q in quotes)
        assert any(o.get("reason") == reason for o in final.origin_assertions)
        assert comment not in final.comment
    else:
        assert final.comment == comment
    if reason == "unverified_standard_scope":
        from pdrd_analysis_service.application.final_evidence import _addressed_review

        verified = replace(item, basis_sources=(object(),))
        assert _addressed_review(verified, item) is verified


def test_addressed_editor_cannot_invent_measurement_without_enrichment():
    """Ветка без дополнительного нормативного поиска тоже защищает значения проекта."""
    from pdrd_analysis_service.application.use_cases.finalization import (
        FinalizeFindings,
    )
    from pdrd_analysis_service.domain.analysis import FindingDraft

    original = "Уточнить обоснование расхода 17 л/с."
    item = FindingDraft(
        "v",
        1,
        "text",
        "other",
        "warning",
        "needs_review",
        original,
        "17 л/с",
        "Проверить.",
        0.8,
        (),
        "",
        (),
        "",
        origin_assertions=(
            {"origin": "vlm", "observations": [{"address": "p1r2", "quote": "17 л/с"}]},
        ),
    )
    final = FinalizeFindings._build_final(
        finding=item,
        item={"comment": "Заменить расход на 24 л/с."},
        available_experience=(),
        normative_candidates=(),
        guard_normative_free_text=False,
    )
    assert final.comment == original


def test_raster_quality_is_a_limitation_without_losing_real_discrepancies():
    """Проверка скана отделяет недостаточную детализацию от расхождения с другим листом."""
    from pdrd_api_gateway.application.report_evidence import display_limitations

    sheet = _sheet()
    sheet.layout["rasters"] = [{"width": 540, "height": 360}]
    text = "Низкая контрастность обозначений затрудняет чтение."
    assert _check(sheet, text) == "raster_reading_limitation"
    assert _check(sheet, text, document_context_source_ids=["D1"]) is None
    assert _check(sheet, "Расхождение параметров насоса.") is None
    assert _check(_sheet(_zone("callout", "Р-5")), text, ("p7r1", "Р-5")) is None
    pages = [
        {
            "page_number": n,
            "extracted_text": "закрытый текст",
            "understanding": {
                "metrics": {
                    "understanding": {"limited_reason": "raster_without_addressed_text"}
                }
            },
        }
        for n in (6, 7)
    ]
    raw = {"findings": [], "pages": pages, "limitations": ["T-first"]}
    compact = report_summary(raw)
    assert len(compact["limitations"]) == 1
    assert compact["limitations"][0].startswith("Стр. 6–7.")
    assert tuple(compact["limitations"]) == display_limitations(
        raw["limitations"], pages
    )
    assert "pages" not in compact and "закрытый текст" not in str(compact)
    assert raw["pages"] == pages and raw["limitations"] == ["T-first"]


def test_internal_addresses_are_projected_without_rewriting_review_or_measurements():
    """В представлениях скрывается только машинный адрес. Материал, код и ручной текст сохраняются."""
    from uuid import uuid4

    from pdrd_api_gateway.application.ports.reviewed_pdf import (
        ReviewedPdfFinding,
        ReviewedPdfManifest,
    )
    from pdrd_api_gateway.application.report_evidence import engineer_text
    from pdrd_api_gateway.application.use_cases.reviewed_pdf_payload import (
        reviewed_payload,
    )

    raw = "Расход по D-p0007-f0006/f0009 составляет 0,15 л/с (p7r65). Шифр D-P7."
    shown = "Расход по стр. 7 составляет 0,15 л/с. Шифр D-P7."
    assert engineer_text(raw) == shown
    items = [{"origin": o, "comment": raw} for o in ("vlm", "manual")]
    assert [v["comment"] for v in report_summary({"findings": items})["findings"]] == [
        shown,
        raw,
    ]
    findings = tuple(
        ReviewedPdfFinding(i, str(i), 7, v["origin"], "wise", raw, "", (), None)
        for i, v in enumerate(items, 1)
    )
    u = uuid4()
    _, report = reviewed_payload(
        ReviewedPdfManifest(u, u, "project.pdf", "a" * 64, 1, "b" * 64, findings)
    )
    assert [f.fields[0].value for f in report.findings] == [shown, raw]
    assert all(v["comment"] == raw for v in items) and all(
        f.text == raw for f in findings
    )


def test_numbering_scope_and_subsection_require_addressed_counterevidence():
    """Разные системы не образуют дубль без общего правила. Расхождение в номере остаётся видимым."""
    from pdrd_analysis_service.domain.structural_evidence import (
        addressed_counterevidence,
    )

    def reason(values, comment, text="", spec=False):
        rows = [{"address": f"p9r{i}", "quote": q} for i, q in enumerate(values, 1)]
        return addressed_counterevidence(
            [
                {
                    "origin": "vlm",
                    "observations": rows,
                    "claim_type": "contradiction",
                    "comment": comment,
                }
            ],
            page=9,
            page_text=text,
            specification_notes=spec,
        )

    claim = "Один и тот же номер у двух устройств."
    rows = ["Насос 2 на системе К3", "Насос 2 на системе К4"]
    assert reason(rows, claim, spec=True) == "numbering_scope_differs_between_systems"
    assert reason(rows, claim, "Сквозная нумерация в проекте", True) is None
    assert reason(rows, claim) is None
    assert reason([rows[0], rows[0]], claim, spec=True) is None
    claim = "Не совпадает код раздела, пропущен Подраздел 6 или сдвиг нумерации."
    row = ["4.7", "ШИФР-ИОС7", "Подраздел 7. Сети"]
    assert (
        reason(row, claim, "Подраздел 6. Схема")
        == "subsection_matches_row_and_previous_present"
    )
    assert reason(row, claim) is None
    assert reason([row[0], row[1], "Подраздел 8"], claim, "Подраздел 6") is None


@pytest.mark.parametrize(
    ("subject", "clause", "keep"),
    [
        ("горячей воды", "используемой тепловой энергии", False),
        ("электроэнергии", "потребляемого газа", False),
        ("газа", "потребляемой электрической энергии", False),
        ("тепловой энергии", "тепловой энергии", True),
        ("воды", "используемой холодной и горячей воды", True),
        ("газа", "воды и газа", True),
        ("газа", "ресурсов", True),
        ("электроэнергии", "газа, электрической энергии и воды", True),
        ("воды", "газа и электроэнергии", False),
    ],
)
def test_editor_must_match_metered_resource(subject, clause, keep):
    """Совпадение соседних слов не связывает учёт разных ресурсов с одним пунктом."""
    from pdrd_analysis_service.application.use_cases.finalization import (
        FinalizeFindings,
    )
    from pdrd_analysis_service.domain.analysis import FindingDraft, NormativeSource

    comment = f"Указать расположение приборов учёта {subject}."
    draft = FindingDraft(
        "reading",
        1,
        "text",
        "other",
        "warning",
        "needs_review",
        comment,
        comment,
        "Уточнить.",
        0.9,
        (),
        "",
        (),
        "",
    )
    text = f"Сведения о нагрузках. Описание приборов учета {clause} и передачи данных."
    source = NormativeSource("N3", "point", 0.98, "СП", None, 1, 0, text)
    final = FinalizeFindings._build_final(
        finding=draft,
        item={"normative_source_ids": ["N3"]},
        available_experience=(),
        normative_candidates=(source,),
        guard_normative_free_text=False,
    )
    assert final.comment == comment and final.status == "needs_review"
    assert final.basis_sources == ((source,) if keep else ())
    trace = next(
        x
        for x in final.origin_assertions
        if x.get("origin") == "finalization_model_output"
    )
    (transition,) = trace["normative_transitions"]
    assert transition["reason"] == (
        "editor_selection" if keep else "different_metered_resource"
    )
