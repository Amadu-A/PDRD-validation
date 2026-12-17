# tests/functional/test_volume_evidence_browser.py

"""Проверка настоящего DOM компактного отчёта в отдельном профиле Edge."""

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlparse

import pytest
from pdrd_api_gateway.application.report_evidence import (
    evidence_details,
    report_summary,
)

from tests.functional.test_native_document_quality import volume_stamps

ROOT = (Path(__file__).parents[2] / "frontend/src").resolve()


@pytest.mark.skipif(
    os.environ.get("PDRD_BROWSER_E2E") != "1" or sys.platform != "win32",
    reason="Проверка интерфейса выполняется в изолированном Edge на Windows.",
)
def test_volume_details_load_once_and_keep_all_destinations():
    """Два раскрытия дают один запрос к источникам и один текст каждой цитаты."""
    playwright = pytest.importorskip("playwright.sync_api")
    finding = json.loads(json.dumps(asdict(volume_stamps(22)[0])))
    result = report_summary(
        {
            "findings": [finding],
            "status": "completed",
            "source_mode": "pdf_only",
            "findings_count": 1,
            "selected_pages": list(range(2, 24)),
        }
    )
    requests = []

    def serve(route):
        """Раздаёт только модули фронтенда и ответ с деталями одной карточки."""
        url = urlparse(route.request.url)
        if url.netloc != "testserver":
            return route.abort()
        if url.path == "/":
            return route.fulfill(
                body="<meta charset=utf-8><body></body>", content_type="text/html"
            )
        if url.path.endswith("/result") and url.query == "evidence_index=0":
            requests.append(url.query)
            return route.fulfill(json=evidence_details(finding))
        path = (ROOT / url.path.lstrip("/")).resolve()
        if path.is_relative_to(ROOT) and path.suffix == ".js" and path.is_file():
            return route.fulfill(path=path, content_type="text/javascript")
        return route.abort()

    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.route("**/*", serve)
            page.goto("http://testserver/")
            page.evaluate(
                """async payload => {
              const { renderAnalysisReport } = await import("/js/features/analysis/report.js");
              document.body.replaceChildren(renderAnalysisReport(
                payload, {jobId:"00000000-0000-4000-8000-000000000121"}
              ));
            }""",
                result,
            )
            card = page.locator("[data-finding-report-card]")
            assert len(card.inner_text()) <= 600 and not requests
            summary = card.locator("details.analysis-result__sources summary").first
            summary.click()
            links = card.locator(".analysis-result__evidence-pages a")
            links.nth(21).wait_for(state="visible")
            assert links.count() == 22
            assert set(
                links.evaluate_all("nodes => nodes.map(n => n.getAttribute('href'))")
            ) == {f"#analysis-page-{n}" for n in range(2, 24)}
            assert card.inner_text().count("Графическая часть") == 1
            summary.click()
            links.first.wait_for(state="hidden")
            summary.click()
            links.last.wait_for(state="visible")
            assert requests == ["evidence_index=0"]
        finally:
            browser.close()
