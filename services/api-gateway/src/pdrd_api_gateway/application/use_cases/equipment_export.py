# services/api-gateway/src/pdrd_api_gateway/application/use_cases/equipment_export.py

"""Выгрузка закреплённого EQ и использованных документов с проверкой SHA-256."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from typing import BinaryIO
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from pdrd_api_gateway.application.ports.equipment_export import EquipmentExportDocuments
from pdrd_api_gateway.application.ports.review import ReviewRequestError
from pdrd_api_gateway.domain.equipment_bundle import bundle_status


def _compatible(row, document):
    """Исключает перенос документов на другую модель и неподтверждённое вхождение."""
    occurrences = row.get("occurrences") or []
    if occurrences and not any(
        part.get("link_status", "confirmed") == "confirmed" for part in occurrences
    ):
        return False

    def key(value):
        return " ".join(str(value).casefold().split())

    for field in ("manufacturer", "model", "article", "variant"):
        expected = (row.get("identity") or {}).get(field) or row.get(field)
        actual = document.get(field)
        if expected and actual and key(expected) != key(actual):
            return False
    return True


def _passport_path(document):
    """Паспорт допускается только при доказанной применимости и разрешённой выдаче."""
    digest = str(document.get("sha256") or "")
    if (
        document.get("document_type") == "passport"
        and document.get("trust_status") == "trusted"
        and document.get("applicability") == "exact_match"
        and not document.get("revision_ambiguous")
        and document.get("redistribution_allowed", True) is True
        and re.fullmatch(r"[a-f0-9]{64}", digest)
    ):
        return f"passports/{digest}.pdf"
    return ""


def _safe_data(value):
    """Убирает из отчёта секретные параметры даже для старых снимков."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key.endswith("url") and isinstance(item, str):
                address = urlsplit(item)
                item = (
                    address._replace(query="", fragment="").geturl()
                    if address.scheme in {"http", "https"}
                    and address.hostname
                    and "@" not in address.netloc
                    else ""
                )
            if key != "storage_reference":
                result[key] = _safe_data(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_safe_data(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class ExportEquipmentBundle:
    """Не подменяет новый EQ исходным устаревшим PDF анализа."""

    documents: EquipmentExportDocuments
    max_bytes: int = 100_000_000

    async def execute(self, proposal: dict, *, bundle: bool) -> bytes:
        """Архив содержит только документы принятой версии и их действительные байты."""
        revision = int(proposal.get("revision") or 0)
        if revision < 1 or proposal.get("search", {}).get("status") in {
            "queued",
            "running",
        }:
            raise ReviewRequestError(
                409, "Дождитесь завершения версии EQ перед выгрузкой."
            )
        report = proposal.get("report") or {}
        rows = report.get("positions") or report.get("models") or []
        pdf = await self.documents.report_pdf(str(proposal["job_id"]), revision, rows)
        if not pdf.startswith(b"%PDF-"):
            raise ReviewRequestError(503, "Document Service не вернул PDF отчёта EQ.")
        if not bundle:
            return pdf
        stream = BytesIO()
        total = len(pdf)
        manifest = {
            "schema": "pdrd.eq-bundle.v1",
            "job_id": proposal["job_id"],
            "revision": revision,
            "report_sha256": sha256(pdf).hexdigest(),
            "documents": [],
            "positions": rows,
        }
        seen = set()
        with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
            archive.writestr("eq-report.pdf", pdf)
            for row in rows:
                document = row.get("document") or {}
                source = document.get("source_id")
                if (
                    not source
                    or source in seen
                    or document.get("redistribution_allowed") is False
                ):
                    continue
                if not re.fullmatch(r"EQ-[A-Za-z0-9-]{1,76}", source):
                    raise ReviewRequestError(
                        503, "Некорректный идентификатор snapshot."
                    )
                seen.add(source)
                content, media_type = await self.documents.document(source)
                total += len(content)
                if total > self.max_bytes:
                    raise ReviewRequestError(
                        413, "Комплект EQ превышает допустимый размер выгрузки."
                    )
                if sha256(content).hexdigest() != document.get("sha256"):
                    raise ReviewRequestError(
                        503, "SHA-256 сохранённого документа EQ не совпадает."
                    )
                if media_type not in {"application/pdf", "text/html"}:
                    raise ReviewRequestError(503, "Недопустимый формат snapshot EQ.")
                path = f"documents/{source}.{'pdf' if media_type == 'application/pdf' else 'html'}"
                archive.writestr(path, content)
                manifest["documents"].append({**document, "file": path})
            archive.writestr(
                "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2)
            )
        return stream.getvalue()

    async def write_project_bundle(
        self,
        proposal: dict,
        stream: BinaryIO,
        *,
        project_pdf: bytes,
        review_revision: int | None = None,
    ) -> None:
        """Пишет закреплённый комплект во временный файл, не меняя PDF согласованной редакции."""
        revision = int(proposal.get("revision") or 0)
        status = bundle_status(proposal.get("search") or {})
        if revision < 1 or status == "unavailable":
            raise ReviewRequestError(409, "Завершённая версия EQ недоступна.")
        if not project_pdf.startswith(b"%PDF-"):
            raise ReviewRequestError(503, "Запрошенная редакция PDF недоступна.")
        report = proposal["report"]
        rows = _safe_data(report.get("positions") or report.get("models") or [])
        manifest = {
            "schema": "pdrd.project-bundle.v1",
            "job_id": str(proposal["job_id"]),
            "revision": revision,
            "review_revision": review_revision,
            "bundle_status": status,
            "search_status": proposal["search"]["status"],
            "project_pdf": "report.pdf",
            "project_sha256": sha256(project_pdf).hexdigest(),
            "applicability_pdf": "eq-report.pdf",
            "positions": rows,
            "documents": [],
        }
        total = 0
        stored = {}
        sources = {}
        with ZipFile(stream, "w", ZIP_DEFLATED) as archive:

            def add(name, data):
                nonlocal total
                total += len(data)
                if total > self.max_bytes:
                    raise ReviewRequestError(
                        413, "Превышен допустимый размер комплекта."
                    )
                archive.writestr(name, data)

            add("report.pdf", project_pdf)
            archive.mkdir("passports/")
            for row in rows:
                document = row.get("document") or {}
                source = str(document.get("source_id") or "")
                if not source:
                    continue
                compatible = _compatible(row, document)
                path = _passport_path(document) if compatible else ""
                document["file"] = path or None
                document["file_status"] = (
                    "included"
                    if path
                    else "identity_uncertain"
                    if not compatible
                    else "distribution_restricted"
                    if document.get("redistribution_allowed") is False
                    else "not_verified_passport"
                )
                if not re.fullmatch(r"EQ-[A-Za-z0-9-]{1,76}", source):
                    raise ReviewRequestError(
                        503, "Некорректный идентификатор документа."
                    )
                if not compatible:
                    continue
                if source in sources:
                    if sources[source] != (document.get("sha256"), path):
                        raise ReviewRequestError(
                            503, "Разные версии одного документа EQ."
                        )
                    continue
                sources[source] = (document.get("sha256"), path)
                manifest["documents"].append(document)
                if not path or path in stored:
                    continue
                content, media = await self.documents.document(source)
                if (
                    media != "application/pdf"
                    or not content.startswith(b"%PDF-")
                    or sha256(content).hexdigest() != document["sha256"]
                ):
                    raise ReviewRequestError(
                        503, "Тип или контрольная сумма паспорта не совпадает."
                    )
                add(path, content)
                stored[path] = source
            table = await self.documents.report_pdf(
                str(proposal["job_id"]),
                revision,
                [{**row, "bundle_status": status} for row in rows],
            )
            if not table.startswith(b"%PDF-"):
                raise ReviewRequestError(
                    503, "Не удалось получить таблицу применимости."
                )
            add("eq-report.pdf", table)
            manifest["applicability_sha256"] = sha256(table).hexdigest()
            add("manifest.json", json.dumps(manifest, ensure_ascii=False).encode())
        if stream.tell() > self.max_bytes:
            raise ReviewRequestError(413, "Превышен допустимый размер комплекта.")
        stream.seek(0)
