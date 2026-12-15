# services/document-service/src/pdrd_document_service/infrastructure/pdf/sheet_cache.py

"""Краткоживущая связь точного PNG с листом оригинала внутри Document Service."""

import json
import struct
import zlib
from collections import OrderedDict
from hashlib import sha256
from threading import RLock
from time import monotonic

from pdrd_document_service.infrastructure.pdf.sheet_reading import build_reading


class SheetCache:
    """Ограничивает общий объём PDF и карт. Один PDF на редакцию, выдача только по паре ключей."""

    def __init__(self, budget=128 * 1024**2, ttl=7200):
        """Ограничивает объём и срок хранения в памяти."""
        self.budget = budget
        self.ttl = ttl
        self._size = 0
        self._docs = OrderedDict()
        self._pages = {}
        self._lock = RLock()

    def _expire(self, now):
        while self._docs:
            revision = next(iter(self._docs))
            _, until, keys, total = self._docs[revision]
            if until > now and self._size <= self.budget:
                break
            self._size -= total
            for key in keys:
                del self._pages[key]
            self._docs.pop(revision)

    def store(self, content, revision, page, number, png, *, spans=None, drawings=None):
        """Маркер без текста листа различает одинаковые пиксели разных страниц и редакций."""
        layout = build_reading(page, number, revision, spans=spans, drawings=drawings)
        chunk = b"tEXtPDRD-Sheet\x00v1/" + layout["page_id"].encode()
        png = (
            png[:33]
            + struct.pack(">I", len(chunk) - 4)
            + chunk
            + struct.pack(">I", zlib.crc32(chunk))
            + png[33:]
        )
        key = sha256(png).hexdigest(), number
        packed = zlib.compress(
            json.dumps(layout, ensure_ascii=False, separators=(",", ":")).encode(), 1
        )
        with self._lock:
            now = monotonic()
            self._expire(now)
            if revision not in self._docs:
                self._size += len(content)
                self._docs[revision] = (content, now + self.ttl, set(), len(content))
            pdf, _, keys, total = self._docs[revision]
            if key not in keys:
                keys.add(key)
                self._pages[key] = revision, packed
                total += len(packed)
                self._size += len(packed)
            self._docs[revision] = (pdf, now + self.ttl, keys, total)
            self._docs.move_to_end(revision)
            self._expire(now)
        return png

    def lookup(self, digest, number):
        """При вытеснении оригинал нельзя подменить похожим изображением."""
        with self._lock:
            self._expire(monotonic())
            record = self._pages.get((digest, number))
            if not record:
                return None
            revision, packed = record
            content = self._docs[revision][0]
        return content, json.loads(zlib.decompress(packed))
