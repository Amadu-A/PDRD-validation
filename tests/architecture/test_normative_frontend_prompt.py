# tests/architecture/test_normative_frontend_prompt.py

"""Architecture tests prompt editor, Word upload и job-id UX."""

from pathlib import Path

REPOSITORY_ROOT = (
    Path(
        __file__,
    )
    .resolve()
    .parents[2]
)

FRONTEND = REPOSITORY_ROOT / "frontend" / "src"

INDEX_HTML = FRONTEND / "index.html"

FORM_JS = FRONTEND / "js" / "features" / "analysis" / "form.js"

REPORT_JS = FRONTEND / "js" / "features" / "analysis" / "report.js"

CATALOG_JS = FRONTEND / "js" / "features" / "normative" / "catalog.js"

PROMPT_JS = FRONTEND / "js" / "features" / "session-prompts.js"

MODAL_JS = FRONTEND / "js" / "components" / "modal.js"

KNOWLEDGE_DOCKERFILE = REPOSITORY_ROOT / "services" / "knowledge-service" / "Dockerfile"


def test_session_editor_replaces_the_normative_sidebar_editor() -> None:
    """Главная страница использует одно окно и не передаёт текст в форме анализа."""
    html = INDEX_HTML.read_text(encoding="utf-8")
    editor = PROMPT_JS.read_text(encoding="utf-8")
    form = FORM_JS.read_text(encoding="utf-8")
    assert "data-prompts-open disabled" in html
    assert "data-session-prompts" in html
    assert "data-prompts-group" in html and 'role="tablist"' in html
    assert "data-normative-prompt" not in html
    assert "/api/v1/session/prompts" in editor
    assert "normative_prompt_override" not in form
    assert "localStorage" not in editor and "sessionStorage" not in editor


def test_normative_upload_accepts_pdf_doc_and_docx() -> None:
    """Frontend разрешает три формата нормативной базы."""
    html = INDEX_HTML.read_text(
        encoding="utf-8",
    )

    catalog = CATALOG_JS.read_text(
        encoding="utf-8",
    )

    for extension in (
        ".pdf",
        ".doc",
        ".docx",
    ):
        assert extension in html
        assert extension in catalog


def test_category_has_explicit_upload_action() -> None:
    """Папка имеет явную загрузку, а не только implicit drop."""
    content = CATALOG_JS.read_text(
        encoding="utf-8",
    )

    assert "data.normativeCategoryUpload" not in content

    assert "normativeCategoryUpload" in content

    assert "openCategoryFilePicker" in content

    assert "Добавить PDF/DOC/DOCX в эту папку" in content


def test_job_id_is_visible_and_copyable() -> None:
    """Modal содержит persistent job-id UX."""
    html = INDEX_HTML.read_text(
        encoding="utf-8",
    )

    modal = MODAL_JS.read_text(
        encoding="utf-8",
    )

    required_hooks = (
        "data-analysis-modal-job",
        "data-analysis-modal-job-id",
        "data-analysis-modal-copy",
    )

    for hook in required_hooks:
        assert hook in html

    assert "setJobId" in modal

    assert "copyText" in modal


def test_final_report_preserves_job_id() -> None:
    """Структурированный финальный результат сохраняет номер задания."""
    content = REPORT_JS.read_text(
        encoding="utf-8",
    )

    assert "jobId = null" in content

    assert "appendOverview(" in content

    assert '"Задание"' in content

    assert "jobId," in content

    assert "analysis-result__job-id" in content


def test_knowledge_image_contains_libreoffice_writer() -> None:
    """Knowledge runtime имеет Word → PDF converter."""
    content = KNOWLEDGE_DOCKERFILE.read_text(
        encoding="utf-8",
    )

    assert "libreoffice-writer" in content
