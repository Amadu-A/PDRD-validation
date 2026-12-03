# services/analysis-service/src/pdrd_analysis_service/application/engineering_review.py

"""Универсальные проверочные вопросы инженерного анализа без экспертного эталона.

Вопросы направляют извлечение связей и поиск применимых норм. Они не утверждают
нарушение и не зависят от номера страницы, конкретного PDF или комментариев человека.
"""

import re

from pdrd_analysis_service.application.prompt_catalog import base_text, instruction
from pdrd_analysis_service.domain.analysis import PageFacts

ENGINEERING_EVIDENCE_RULES = base_text("normative.evidence")

_SYSTEM_QUESTIONS = (
    (
        "водоснаб|водопровод|пожаротуш|гидрант|насос|\\bв[12]\\b",
        "normative.questions_water",
    ),
    ("отоплен|вентиля|теплоснаб|котель|\\bов\\b|\\bтм\\b", "normative.questions_heat"),
    ("электр|кабел|\\bэом\\b|\\bэс\\b", "normative.questions_electric"),
    (
        "автомат|контроллер|сигнализа|\\bаку?\\b|\\bскуд\\b|\\bпс\\b",
        "normative.questions_automation",
    ),
    (
        "конструк|фундамент|грунт|сейсм|\\bкр\\b|\\bкж\\b",
        "normative.questions_construction",
    ),
)


def engineering_questions(facts: PageFacts, text: str = "") -> tuple[str, ...]:
    """Выбирает вопросы по наблюдаемому содержанию, не подставляя проектные параметры."""
    content = " ".join(
        (facts.discipline, facts.summary, *facts.objects, *facts.labels, text)
    )
    questions = instruction("normative.questions_general").splitlines()
    for pattern, related in _SYSTEM_QUESTIONS:
        if re.search(pattern, content, re.IGNORECASE):
            questions.extend(instruction(related).splitlines())
    for pattern, related in (
        ("мерзл|грунт|проклад", "normative.questions_ground"),
        ("труб|водоснаб|водопровод", "normative.questions_piping"),
        ("схем|черт[её]ж|выноск", "normative.questions_drawing"),
        ("приложен|таблиц|содержани", "normative.questions_references"),
    ):
        if re.search(pattern, content, re.I):
            questions.extend(instruction(related).splitlines())
    return tuple(questions)
