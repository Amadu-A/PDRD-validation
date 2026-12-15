# tests/architecture/test_normative_enrichment_pipeline.py

"""Архитектурные проверки сохранения замечаний при нормативном обогащении."""

import json
from pathlib import Path

PROJECT_ROOT = (
    Path(
        __file__,
    )
    .resolve()
    .parents[2]
)

WORKFLOW_PATH = PROJECT_ROOT / "n8n" / "workflows" / "analysis-v2-pdf.json"

ANALYSIS_SCHEMA_PATH = (
    PROJECT_ROOT
    / "services"
    / "analysis-service"
    / "src"
    / "pdrd_analysis_service"
    / "transport"
    / "http"
    / "schemas.py"
)

ANALYSIS_ROUTES_PATH = (
    PROJECT_ROOT
    / "services"
    / "analysis-service"
    / "src"
    / "pdrd_analysis_service"
    / "transport"
    / "http"
    / "routes.py"
)

KNOWLEDGE_SEARCH_SCHEMA_PATH = (
    PROJECT_ROOT
    / "services"
    / "knowledge-service"
    / "src"
    / "pdrd_knowledge_service"
    / "transport"
    / "http"
    / "schemas"
    / "search.py"
)

KNOWLEDGE_SEARCH_ROUTER_PATH = (
    PROJECT_ROOT
    / "services"
    / "knowledge-service"
    / "src"
    / "pdrd_knowledge_service"
    / "transport"
    / "http"
    / "routers"
    / "search.py"
)


def _load_workflow() -> dict[str, object]:
    """Читает PDF workflow."""
    return json.loads(
        WORKFLOW_PATH.read_text(
            encoding="utf-8",
        )
    )


def _nodes_by_name(
    workflow: dict[str, object],
) -> dict[str, dict[str, object]]:
    """Индексирует workflow nodes по name."""
    nodes = workflow["nodes"]

    assert isinstance(
        nodes,
        list,
    )

    return {
        node["name"]: node
        for node in nodes
        if isinstance(
            node,
            dict,
        )
    }


def _direct_functional_successor(
    workflow: dict[str, object],
    source_name: str,
) -> str:
    """Возвращает единственный прямой non-progress successor."""
    connections = workflow["connections"]

    assert isinstance(
        connections,
        dict,
    )

    source = connections[source_name]

    assert isinstance(
        source,
        dict,
    )

    main = source["main"]

    assert isinstance(
        main,
        list,
    )
    assert main

    branch = main[0]

    assert isinstance(
        branch,
        list,
    )

    successors = [
        str(
            connection["node"],
        )
        for connection in branch
        if (
            isinstance(
                connection,
                dict,
            )
            and "node" in connection
        )
    ]

    functional = [
        node_name
        for node_name in successors
        if not node_name.startswith(
            "Progress ",
        )
    ]

    assert (
        len(
            functional,
        )
        == 1
    ), (
        source_name,
        successors,
        functional,
    )

    return functional[0]


def _functional_successor(
    workflow: dict[str, object],
    source_name: str,
) -> str:
    """Возвращает бизнес-successor, прозрачно проходя Progress Gate."""
    current_name = source_name
    visited: set[str] = set()

    for _ in range(
        16,
    ):
        successor = _direct_functional_successor(
            workflow,
            current_name,
        )

        if not (
            successor.startswith("Gate ")
            or successor.startswith(("Stored ", "Read Stored "))
            or successor
            in {
                "Resolve Norm Check Response",
                "Resolve Cross-Page Response",
                "Resolve Finalization Response",
            }
            or (successor.startswith("Continue ") and successor.endswith(" Response"))
        ):
            return successor

        assert successor not in visited, (
            source_name,
            successor,
        )

        visited.add(
            successor,
        )

        current_name = successor

    raise AssertionError(f"Превышена глубина progress gate chain: {source_name}")


def test_pdf_workflow_has_finding_local_normative_enrichment() -> None:
    """PDF pipeline обогащает весь lossless merged finding set."""
    workflow = _load_workflow()

    nodes = _nodes_by_name(
        workflow,
    )

    assert "Merge Finding Candidates" in nodes

    assert "Prepare Finding Normative Queries" in nodes

    assert "Search Finding Norms" in nodes

    assert (
        _direct_functional_successor(workflow, "Continue Cross-Page Consistency")
        == "Check Cross-Page Consistency"
    )
    assert (
        _functional_successor(workflow, "Check Cross-Page Consistency")
        == "Merge Cross-Page Checks"
    )
    assert (
        _functional_successor(workflow, "Merge Cross-Page Checks")
        == "Merge Finding Candidates"
    )

    assert (
        _functional_successor(
            workflow,
            "Merge Finding Candidates",
        )
        == "Collect Equipment Candidates"
    )
    assert (
        workflow["connections"]["Merge Equipment Candidates"]["main"][0][0]["node"]
        == "Gate Enrich Findings"
    )
    assert (
        workflow["connections"]["Restore Equipment Pages"]["main"][0][0]["node"]
        == "Gate Enrich Findings"
    )
    assert (
        _functional_successor(workflow, "Gate Enrich Findings")
        == "Prepare Finding Normative Queries"
    )

    assert (
        _functional_successor(
            workflow,
            "Prepare Finding Normative Queries",
        )
        == "Search Finding Norms"
    )

    assert (
        _functional_successor(
            workflow,
            "Search Finding Norms",
        )
        == "Prepare Experience Queries"
    )

    merge_parameters = nodes["Merge Finding Candidates"]["parameters"]

    assert isinstance(
        merge_parameters,
        dict,
    )

    merge_code = str(
        merge_parameters["jsCode"],
    )

    assert "normativeFindings" in merge_code

    assert "technicalAssignmentFindings" in merge_code

    assert "confidence" not in merge_code

    assert ".filter(" not in merge_code

    prepare_parameters = nodes["Prepare Finding Normative Queries"]["parameters"]

    assert isinstance(
        prepare_parameters,
        dict,
    )

    prepare_code = str(
        prepare_parameters["jsCode"],
    )

    assert "finding.experience_query" not in prepare_code
    assert "property_key" in prepare_code and "conditions" in prepare_code

    assert "normative_query_items" in prepare_code

    assert "finding_id" in prepare_code

    assert ".slice(0, 10)" not in prepare_code

    search_parameters = nodes["Search Finding Norms"]["parameters"]

    assert isinstance(
        search_parameters,
        dict,
    )

    assert search_parameters["url"] == (
        "http://pdrd-knowledge-service:8401/internal/v1/search/normative-grouped"
    )

    search_body = str(
        search_parameters["body"],
    )

    assert "normative_section_id" in search_body

    assert "normative_document_ids" in search_body

    prepare_experience_parameters = nodes["Prepare Experience Queries"]["parameters"]

    assert isinstance(
        prepare_experience_parameters,
        dict,
    )

    prepare_experience_code = str(
        prepare_experience_parameters["jsCode"],
    )

    assert "normative_candidates_by_finding" in prepare_experience_code

    assert "normative_query_items" in prepare_experience_code

    assert "NQ${index + 1}_${sourceIndex + 1}" in prepare_experience_code

    build_map_parameters = nodes["Build Experience Map"]["parameters"]

    assert isinstance(
        build_map_parameters,
        dict,
    )

    build_map_code = str(
        build_map_parameters["jsCode"],
    )

    assert "normative_candidates_by_finding" in build_map_code

    finalize_parameters = nodes["Finalize Findings"]["parameters"]

    assert isinstance(
        finalize_parameters,
        dict,
    )

    finalize_body = str(
        finalize_parameters["body"],
    )

    assert "normative_candidates_by_finding" in finalize_body

    assert "$json.normative_candidates ?? []" not in finalize_body

    page_parameters = nodes["Build Page Result"]["parameters"]

    assert isinstance(
        page_parameters,
        dict,
    )

    page_code = str(
        page_parameters["jsCode"],
    )

    assert "Normalize Requirement Search" in page_code

    assert "technical_assignment_first_pass" in page_code

    assert "finding_candidates" in page_code

    assert "normative_enrichment" in page_code

    assert "findings_with_candidates" in page_code

    aggregate_parameters = nodes["Aggregate PDF Result"]["parameters"]

    assert isinstance(
        aggregate_parameters,
        dict,
    )

    aggregate_code = str(
        aggregate_parameters["jsCode"],
    )

    assert "technical_assignment_first_pass" in aggregate_code

    assert "finding_candidate_merge" in aggregate_code

    assert "finding_normative_search" in aggregate_code


def test_analysis_transport_passes_candidate_map() -> None:
    """Analysis HTTP transport проводит candidate map без flattening."""
    schema_text = ANALYSIS_SCHEMA_PATH.read_text(
        encoding="utf-8",
    )

    routes_text = ANALYSIS_ROUTES_PATH.read_text(
        encoding="utf-8",
    )

    assert "normative_candidates_by_finding: dict[" in schema_text

    assert "NormativeSourcePayload" in schema_text

    assert "normative_candidates_by_finding={" in routes_text

    assert "request.normative_candidates_by_finding.items()" in routes_text


def test_knowledge_service_has_grouped_normative_contract() -> None:
    """Knowledge Service batch-ищет N и возвращает result на каждый query."""
    schema_text = KNOWLEDGE_SEARCH_SCHEMA_PATH.read_text(
        encoding="utf-8",
    )

    router_text = KNOWLEDGE_SEARCH_ROUTER_PATH.read_text(
        encoding="utf-8",
    )

    assert "class NormativeGroupedSearchItemResponse" in schema_text

    assert "class NormativeGroupedSearchResponse" in schema_text

    assert '"/normative-grouped"' in router_text

    assert "container.search_normative.execute_grouped(" in router_text

    assert "NormativeGroupedSearchItemResponse(" in router_text
