# tests/architecture/test_session_prompt_coverage.py

"""Закрепляет границу между зарегистрированными инструкциями и данными запроса."""

import ast
import json
from collections import Counter
from pathlib import Path

from pdrd_analysis_service.application.prompt_catalog import catalog

_SOURCE = Path("services/analysis-service/src/pdrd_analysis_service")
_STAGES = {
    "application/equipment_vision.py": "equipment.document",
    "application/graphical_refinement.py": "graphics.refine",
    "application/sheet_detail.py": "graphics.legend",
    "application/specification_refinement.py": "specification.refine",
    "application/use_cases/document_context.py": "document.consistency",
    "application/use_cases/finalization.py": "finalization.findings",
    "application/use_cases/finding_localization.py": "graphics.localization",
    "application/use_cases/normative.py": "normative.check",
    "application/use_cases/project_context.py": "project_context.validate",
    "application/use_cases/technical_assignment_validation.py": "technical_assignment.check",
    "application/use_cases/understanding.py": "understanding.page",
}
# Обёртки передают уже сформированный запрос без собственных инструкций.
_DELEGATIONS = {
    "application/limited_vision.py": 1,
    "application/understanding_metrics.py": 1,
    "infrastructure/vllm_cache.py": 2,
}


def test_every_vision_call_is_mapped_to_the_prompt_catalog():
    """Новый потребитель модели требует указать источник его инструкций."""
    trees = {
        path.relative_to(_SOURCE).as_posix(): ast.parse(
            path.read_text(encoding="utf-8")
        )
        for path in _SOURCE.rglob("*.py")
    }
    direct = Counter()
    delegated = Counter()
    for path, tree in trees.items():
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not isinstance(
                call.func, ast.Attribute
            ):
                continue
            if call.func.attr != "generate_json":
                continue
            if ast.unparse(call.func.value) == "self.vision_model":
                assert {"prompt", "schema"}.issubset(kw.arg for kw in call.keywords)
                direct[path] += 1
            else:
                assert ast.unparse(call.func.value) in {
                    "self.delegate",
                    "self._delegate",
                }
                delegated[path] += 1
    assert direct == Counter(_STAGES.keys())
    assert delegated == _DELEGATIONS

    registered = {row["id"] for row in catalog()}
    used = set()
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "instruction"
            ):
                argument = node.args[0]
                if isinstance(argument, ast.Constant):
                    used.add(argument.value)
                else:
                    assert path == "application/engineering_review.py"
            # Предметные группы выбираются программно по извлечённым фактам.
            if (
                path == "application/engineering_review.py"
                and isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.startswith("normative.questions_")
            ):
                used.add(node.value)
    assert used == registered
    assert set(_STAGES.values()) <= registered


def test_workflows_keep_the_same_snapshot_through_all_model_stages():
    """PDF, CAD и PDF+CAD передают защищённую ссылку и подтверждают версию."""
    workflows = Path("n8n/workflows")
    for mode in ("pdf", "cad", "pdf-cad"):
        data = json.loads(
            (workflows / f"analysis-v2-{mode}.json").read_text(encoding="utf-8")
        )
        nodes = data["nodes"]
        assert any(
            "prompt_snapshot_digest" in node["parameters"].get("jsCode", "")
            for node in nodes
        )
        for node in nodes:
            params = node["parameters"]
            url = params.get("url", "")
            if "pdrd-document-service:" in url:
                assert "X-PDRD-Prompt-Snapshot" not in json.dumps(params), node["name"]
            if "pdrd-analysis-service:" in url:
                assert params["sendHeaders"] is True, node["name"]
                headers = {
                    item["name"]: item["value"]
                    for item in params["headerParameters"]["parameters"]
                }
                assert "prompt_snapshot_ref" in headers["X-PDRD-Prompt-Snapshot"], node[
                    "name"
                ]
