# services/analysis-service/src/pdrd_analysis_service/infrastructure/sheet_reader.py

"""Получение адресуемого листа в приватной сети PDRD."""

import base64
import logging

import httpx

logger = logging.getLogger(__name__)


class HttpSheetReader:
    """Запрашивает карту или уточнение из того же оригинала."""

    def __init__(self, url):
        """Закрепляет адрес внутреннего API документа."""
        self._url = url.rstrip("/") + "/internal/v1/pdf/reading"

    async def read(self, digest, page, regions):
        """Отсутствие карты не является свидетельством отсутствия текста."""
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=25) as client:
                response = await client.post(
                    self._url,
                    json={
                        "image_sha256": digest,
                        "page_number": page,
                        "regions": regions,
                    },
                )
                response.raise_for_status()
                result = response.json()
                if regions:
                    result["images"] = [
                        base64.b64decode(image, validate=True)
                        for image in result["images"]
                    ]
                return result
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning(
                "sheet_request_failed page=%s error=%s", page, type(exc).__name__
            )
            return None
