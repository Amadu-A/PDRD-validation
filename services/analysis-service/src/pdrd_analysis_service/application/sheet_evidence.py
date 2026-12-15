# services/analysis-service/src/pdrd_analysis_service/application/sheet_evidence.py

"""Проверка адресов, границ ячейки и разночтений перед объединением замечаний."""

import re
from collections import defaultdict

from pdrd_analysis_service.application.sheet import Sheet, current_sheet

_REPEAT = re.compile(
    r"\b(?:повтор\w*|дубл\w*|дважды|трижды|троекрат\w*|двоени\w*)", re.I
)
_CELL_REPEAT = re.compile(
    r"\b(ГОСТ\s+(?:Р\s+)?\d+(?:[.-]\d+)*|[а-яa-z]{3,}(?:[\s-]+[а-яa-z]{2,}){1,10})[\s,;/–-]+\1\b",
    re.I,
)
_CODE = re.compile(r"(?<![\w-])[А-ЯA-Z]{1,4}\d+(?:[-.]\d+)*(?![\w-])")
_MARGIN = re.compile(r"\bвзам\b(?:\.?\s*инв)?|инв\.?\s*№|подп\.?\s*и\s*дата", re.I)


def _compact(value):
    return re.sub(r"\s+", "", value).casefold()


def _rows(sheet):
    rows = defaultdict(dict)
    for address, r in sheet.addresses.items():
        if r["kind"] == "specification":
            rows[r["row_id"]][r["column_id"]] = (address, r)
    return rows


def unit_pairs(sheet):
    """Сравнивает единицы строк одной таблицы только при одинаковых имени и исполнении."""
    groups = defaultdict(list)
    for cells in _rows(sheet).values():
        names = [
            r
            for _, r in cells.values()
            if "наименован" in _compact(r.get("header", ""))
        ]
        units = [(key, r) for key, r in cells.values() if r.get("unit")]
        if len(units) != 1 or len(names) != 1 or not names[0]["text"].strip():
            continue
        key, r = units[0]
        if r["quality"] != "read":
            continue
        name = names[0]["text"]
        versions = tuple(
            (col, _compact(t["text"]))
            for col, (_, t) in sorted(cells.items())
            if names[0]["column_id"] < col < r["column_id"]
        )
        groups[r["table_id"], _compact(name), versions].append(
            (key, r["unit"], cells[min(cells)][1]["text"], name)
        )
    return [items for items in groups.values() if len(items) > 1]


def _text(sheet, key):
    r = sheet.addresses[key]
    return sheet.details.get(key, r["text"] if r["quality"] == "read" else "")


def check_observations(candidate):
    """Отклоняет ошибку чтения до склейки и после детерминированного восстановления."""
    sheet = current_sheet.get()
    if not sheet:
        return None
    if not sheet.addresses:
        # Свойства растра не доказывают дефект обозначений в самом проекте.
        comment = candidate.get("comment") or ""
        if (
            sheet.layout.get("rasters")
            and re.search(
                r"низк\w+ (?:контрастност|разрешен)|размыт|неразборчив|плохо чита",
                comment,
                re.I,
            )
            and not re.search(r"противореч|расхожд|дублир|несовпад", comment, re.I)
            and not any(
                candidate.get(key)
                for key in (
                    "normative_source_ids",
                    "document_context_source_ids",
                    "technical_assignment_source_ids",
                    "user_package_source_ids",
                )
            )
        ):
            return "raster_reading_limitation"
        return None
    observations = candidate.get("observations", [])
    located = {}
    for observation in observations:
        key = observation.get("address")
        if key not in sheet.addresses:
            return "unknown_sheet_address"
        if observation.get("ambiguous") or not _text(sheet, key):
            return "uncertain_reading"
        quote = _compact(observation.get("quote", ""))
        if not quote or quote not in _compact(_text(sheet, key)):
            return "unverified_sheet_quote"
        located[key] = sheet.addresses[key]
    external = any(
        candidate.get(name)
        for name in (
            "document_context_source_ids",
            "technical_assignment_source_ids",
            "normative_source_ids",
            "user_package_source_ids",
        )
    )
    if (
        candidate.get("claim_type") == "contradiction"
        and len(located) < 2
        and not external
    ):
        return "missing_comparison_side"
    claim = candidate.get("comment", "") + " " + candidate.get("evidence", "")
    if (
        _MARGIN.search(claim)
        and any(
            r["kind"] == "margin" and _MARGIN.search(r["text"])
            for r in sheet.addresses.values()
        )
        and not any(
            r["kind"] == "body" and _MARGIN.search(r["text"])
            for r in sheet.addresses.values()
        )
    ):
        return "margin_not_paragraph"
    if (
        _REPEAT.search(claim)
        and located
        and all(r["kind"] in {"stamp", "margin"} for r in located.values())
        and re.search(r"позици|маркиров|обозначени", claim, re.I)
    ):
        return "position_outside_drawing"
    if re.search(r"таблиц", claim, re.I) and re.search(
        r"противореч|несогласов|расхожд|разн\w* (?:ссыл|номер)|ссылк|отсутств|вместо",
        claim,
        re.I,
    ):
        condition = ""
        sections = set()
        for key, row in sheet.addresses.items():
            m = re.search(
                r"для объектов ((?:не)?производственного) назначения", row["text"], re.I
            )
            if m:
                condition = m[1].casefold()
            if key in located and condition:
                sections.add(condition)
        if len(sections) > 1:
            return "different_subsections"
        if (
            not external
            and re.search(r"ссылк", claim, re.I)
            and re.search(
                r"на (?:этой |данной |данном |этом )?(?:страниц|лист)", claim, re.I
            )
            and re.search(r"отсутств|нет |не представлен|не найден", claim, re.I)
            and not re.search(
                r"на этом же листе|на настоящем листе",
                " ".join(_text(sheet, k) for k in located),
                re.I,
            )
        ):
            return "reference_need_not_be_on_same_page"
    if re.search(r"легенд|условн\w* обозначен|экспликац", claim, re.I):
        for code in _CODE.findall(claim):
            if any(
                r["kind"] == "legend" and r["text"] == code and _text(sheet, k) != code
                for k, r in sheet.addresses.items()
            ):
                return "unverified_legend_symbol"
    if _REPEAT.search(claim):
        if any(
            row["kind"] == "stamp"
            and row.get("source") == "shx"
            and re.search(r"([\w./-]{6,}).*\1", row["text"])
            and (key in located or row["text"] in claim)
            for key, row in sheet.addresses.items()
        ):
            return "ambiguous_shx_stamp"
        if any(
            r["kind"] == "stamp"
            and re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{2,4}", r["text"])
            and r["text"] in claim
            for r in sheet.addresses.values()
        ) and not any(
            r["kind"] == "callout" and r["text"] in claim for r in located.values()
        ):
            return "stamp_date_not_position"
        if re.search(
            r"ячейк|наименован|троекрат|трижды|ГОСТ", claim, re.I
        ) and not re.search(
            r"разн\w+ (?:строк|ячей|колон)|между (?:строк|ячей|колон)", claim, re.I
        ):
            cells = [k for k, r in located.items() if "row_id" in r]
            if cells and not any(_CELL_REPEAT.search(_text(sheet, k)) for k in cells):
                return "no_repeat_within_cell"
    if re.search(r"единиц\w* измерен|м³|м3\b", claim, re.I):
        for group in unit_pairs(sheet):
            if (
                group[0][3].lower() in claim.lower()
                and len({item[1] for item in group}) == 1
                and re.search(
                    r"различ|разн|не совпад|отлич|несоответ|расхожд|вместо", claim, re.I
                )
                and not external
                and re.search(r"единиц|размерност", claim, re.I)
            ):
                return "matching_units"
    if re.search(r"%%[cCdDpP]", claim) and any(
        r.get("source") == "shx" and re.search(r"%%[cCdDpP]", r["original"])
        for r in located.values()
    ):
        return "cad_control_sequence"
    if re.search(r"[\u3400-\u9fff]", claim) and not external:
        glyphs = set(re.findall(r"[\u3400-\u9fff]", claim))
        if not glyphs.issubset(set("".join(_text(sheet, k) for k in sheet.addresses))):
            return "unknown_glyph"
    if (
        "observations" in candidate
        and not located
        and not candidate.get("visual_regions")
    ):
        return "no_page_observation"
    if located:
        candidate["visual_regions"] = [
            {**{k: round(x) for k, x in r["bbox"].items()}, "confidence": 1.0}
            for r in located.values()
            if round(r["bbox"]["x_max"]) > round(r["bbox"]["x_min"])
            and round(r["bbox"]["y_max"]) > round(r["bbox"]["y_min"])
        ]
    return None


def cell_questions(sheet: Sheet):
    """Формирует предметные вопросы из различных единиц и дословных повторов внутри ячейки."""

    def question(comment, keys):
        obs = [
            {"address": k, "quote": _text(sheet, k), "ambiguous": False} for k in keys
        ]
        return {
            "__cell": True,
            "category": "document_consistency",
            "severity": "warning",
            "status": "needs_review",
            "claim_type": "documentation",
            "comment": comment,
            "evidence": " · ".join(t["quote"] for t in obs),
            "observations": obs,
            "confidence": 0.8,
            "recommendation_draft": "",
            "object_ref": keys[0],
            "normative_source_ids": [],
            "technical_assignment_source_ids": [],
            "user_package_source_ids": [],
            "visual_regions": [],
        }

    for group in unit_pairs(sheet):
        key, unit, pos, name = group[0]
        for other, value, number, _ in group[1:]:
            if unit.rstrip(".").casefold() != value.rstrip(".").casefold():
                yield question(
                    f"Уточнить единицы для «{name}». В поз. {pos} указано {unit}, в поз. {number} — {value}.",
                    [key, other],
                )
    for key, expected, other, observed in linked_codes(sheet):
        yield question(
            f"Проверить обозначение одной сети. В легенде «{expected}», на схеме «{observed}».",
            [key, other],
        )
    for key, r in sheet.addresses.items():
        if r["kind"] not in {"inventory", "specification", "legend", "table"}:
            continue
        match = _CELL_REPEAT.search(_text(sheet, key))
        if match:
            yield question(
                f"В одной ячейке повторяется «{match[1]}». Проверить запись.", [key]
            )


def linked_codes(sheet):
    """Сравнивает только коды одного объекта или однозначный остаток полной пары наборов."""
    linked = defaultdict(lambda: defaultdict(dict))
    for key, r in sheet.addresses.items():
        value = _text(sheet, key)
        if r["kind"] not in {"legend", "callout"} or not _CODE.fullmatch(value):
            continue
        if r["kind"] == "legend" and r.get("column_id", 0) != 0:
            continue
        family = re.match(r"[А-ЯA-Z]+", value)[0]
        scope = (r.get("object_id"), family)
        linked[scope][r["kind"]].setdefault(value, key)
    for (obj, _), sets in linked.items():
        legend, plan = sets["legend"], sets["callout"]
        if not obj and not (legend.keys() & plan.keys()):
            continue
        only_leg = legend.keys() - plan.keys()
        only_plan = plan.keys() - legend.keys()
        if len(only_leg) == len(only_plan) == 1:
            (a,) = only_leg
            (b,) = only_plan
            yield legend[a], a, plan[b], b
