# services/analysis-service/src/pdrd_analysis_service/infrastructure/input_probe.py

"""Добровольный перехват тела запроса исключительно в контексте изолированного испытания."""

import base64
import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from io import BytesIO
from uuid import uuid4

from PIL import Image

from pdrd_analysis_service.application.performance import current_profile
from pdrd_analysis_service.application.prompt_catalog import prompt_snapshot_digest
from pdrd_analysis_service.application.sheet import current_sheet

_probe = ContextVar("vlm_input_probe", default=None)


@contextmanager
def observe_requests(sink, *, pages=()):
    """Включает приёмник только у вызывающего теста. Настроек HTTP и глобальной записи нет."""
    token = _probe.set((sink, frozenset(pages)))
    try:
        yield
    finally:
        _probe.reset(token)


def capture_response(response, *, stage, attempt, estimate, counted, limit):
    """Анализирует только отправленный JSON и ответ провайдера без заголовков и URL."""
    target = _probe.get()
    if target is None:
        return
    sink, pages = target
    payload = json.loads(response.request.content)
    parts = payload["messages"][0]["content"]
    text = (
        parts
        if isinstance(parts, str)
        else "\n".join(p.get("text", "") for p in parts if p["type"] == "text")
    )
    profile = current_profile.get()
    sheet = current_sheet.get()
    match = re.match(r"[^:]+:(\d+)", stage)
    page = profile.page if profile else int(match[1]) if match else None
    record = {
        "id": uuid4().hex,
        "stage": stage,
        "attempt": attempt,
        "page": page,
        "document_id": profile.document_id if profile else None,
        "model": payload["model"],
        "budget": payload["max_tokens"],
        "http": response.status_code,
        "snapshot_digest": prompt_snapshot_digest(),
        "estimated_tokens": estimate,
        "counted_tokens": counted,
        "limit": limit,
        "chars": len(text),
        "section_chars": [len(v) for v in re.split(r"\n\s*\n", text)],
        "schema_digest": hashlib.sha256(
            json.dumps(payload.get("response_format"), sort_keys=True).encode()
        ).hexdigest(),
        "prompt_digest": hashlib.sha256(text.encode()).hexdigest(),
        "images": [],
    }
    if sheet:
        record.update(
            sheet=sheet.layout.get("sheet"),
            page_id=sheet.layout["page_id"],
            revision=sheet.layout["revision"],
            geometry=sheet.layout["geometry"],
            overview=sheet.digest,
            regions=len(sheet.addresses),
            omitted=sheet.omitted,
        )
    images = []
    for part in parts if isinstance(parts, list) else []:
        if part["type"] != "image_url":
            continue
        binary = base64.b64decode(
            part["image_url"]["url"].split(",", 1)[1], validate=True
        )
        digest = hashlib.sha256(binary).hexdigest()
        with Image.open(BytesIO(binary)) as image:
            record["images"].append(
                {
                    "size": image.size,
                    "format": image.format,
                    "mode": image.mode,
                    "bytes": len(binary),
                    "sha256": digest,
                    "crop": sheet.bounds.get(digest) if sheet else None,
                }
            )
        images.append(binary)
    if response.is_success:
        try:
            answer = response.json()
        except ValueError:
            record["finish_reason"] = "invalid_json"
        else:
            if isinstance(answer, dict) and answer.get("choices"):
                record.update(
                    usage=answer.get("usage"),
                    finish_reason=answer["choices"][0].get("finish_reason"),
                )
    sink(
        record, text if page in pages else None, tuple(images) if page in pages else ()
    )
