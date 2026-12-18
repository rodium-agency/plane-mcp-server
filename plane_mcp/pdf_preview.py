"""Bounded, offline preview of a PDF attachment.

`workitem_attachment read` hands the bytes of a PDF here once the Plane API has
authorised the caller and the payload has been fetched under `PDF_READ_LIMIT`.
Everything happens in memory -- PDFium reads from a byte buffer, pages are
encoded to PNG with the standard library -- so no temporary file is ever
written and there is nothing left to clean up.

PDFium is used without its form environment: no JavaScript, no XFA, no
annotation actions, and it never resolves a link or a remote resource named
inside the document. Nothing here logs document content.

Library: pypdfium2 (Apache-2.0 / BSD-3-Clause, PDFium BSD-3-Clause).
"""

from __future__ import annotations

import struct
import threading
import time
import zlib
from dataclasses import dataclass, field

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

# ── Limits ────────────────────────────────────────────────────────────────────
PDF_READ_LIMIT = 20 * 1024 * 1024  # bytes fetched per PDF
PDF_MAX_PAGES_PER_CALL = 5  # pages rendered by one call
PDF_RENDER_DPI = 110  # target resolution of a rendered page
PDF_MAX_SIDE_PX = 1600  # neither side of a rendered page exceeds this
PDF_RENDER_BUDGET_SECONDS = 20.0  # no new page is started past this
PDF_TEXT_LIMIT = 20_000  # characters of extracted text per page

# PDFium is not thread-safe; FastMCP runs sync tools on worker threads.
_PDFIUM_LOCK = threading.Lock()


class PdfPreviewError(ValueError):
    """A PDF that cannot be previewed, with a message the caller can act on."""


@dataclass
class RenderedPage:
    number: int
    png: bytes
    width: int
    height: int
    text: str | None = None
    text_truncated: bool = False


@dataclass
class PdfPreview:
    page_count: int
    pages: list[RenderedPage] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)  # requested but not rendered (time budget)


def parse_pages(spec: str) -> tuple[int, int]:
    """'3' -> (3, 3); '2-4' -> (2, 4). 1-based, inclusive."""
    raw = spec.strip().replace(" ", "")
    first, sep, last = raw.partition("-")
    try:
        start = int(first)
        end = int(last) if sep else start
    except ValueError:
        raise PdfPreviewError(f"pages must be a page number or a range such as '2-4', got {spec!r}.") from None
    if start < 1 or end < start:
        raise PdfPreviewError(f"pages must be a page number or an ascending range starting at 1, got {spec!r}.")
    if end - start + 1 > PDF_MAX_PAGES_PER_CALL:
        raise PdfPreviewError(
            f"pages {spec!r} asks for {end - start + 1} pages; at most {PDF_MAX_PAGES_PER_CALL} are rendered per call."
            " Request a shorter range."
        )
    return start, end


def _open(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        if exc.err_code == pdfium_c.FPDF_ERR_PASSWORD:
            raise PdfPreviewError(
                "The PDF is password-protected and cannot be previewed. Use the download_url action."
            ) from None
        if exc.err_code == pdfium_c.FPDF_ERR_SECURITY:
            raise PdfPreviewError(
                "The PDF uses an unsupported security handler and cannot be previewed. Use the download_url action."
            ) from None
        raise PdfPreviewError("The file is not a valid PDF or is damaged, and cannot be previewed.") from None


def page_count(data: bytes) -> int:
    with _PDFIUM_LOCK:
        doc = _open(data)
        try:
            return len(doc)
        finally:
            doc.close()


def render(data: bytes, start: int, end: int, *, include_text: bool = False) -> PdfPreview:
    """Render pages start..end (1-based, inclusive) of `data`."""
    deadline = time.monotonic() + PDF_RENDER_BUDGET_SECONDS
    with _PDFIUM_LOCK:
        doc = _open(data)
        try:
            count = len(doc)
            if count == 0:
                raise PdfPreviewError("The PDF has no pages.")
            if start > count or end > count:
                raise PdfPreviewError(
                    f"Page {end if start <= count else start} is out of range: the PDF has {count} page"
                    f"{'s' if count != 1 else ''} (1-{count})."
                )
            preview = PdfPreview(page_count=count)
            for number in range(start, end + 1):
                if preview.pages and time.monotonic() > deadline:
                    preview.skipped = list(range(number, end + 1))
                    break
                preview.pages.append(_render_page(doc, number, include_text))
            return preview
        finally:
            doc.close()


def _render_page(doc: pdfium.PdfDocument, number: int, include_text: bool) -> RenderedPage:
    page = doc[number - 1]
    try:
        width_pt, height_pt = page.get_size()
        scale = PDF_RENDER_DPI / 72
        longest = max(width_pt, height_pt, 1.0)
        scale = min(scale, PDF_MAX_SIDE_PX / longest)
        bitmap = page.render(scale=scale, rev_byteorder=True, may_draw_forms=False)
        try:
            png = _encode_png(bitmap)
            width, height = bitmap.width, bitmap.height
        finally:
            bitmap.close()

        text = None
        truncated = False
        if include_text:
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_bounded() or ""
            finally:
                textpage.close()
            text = text.replace("\r\n", "\n")
            if len(text) > PDF_TEXT_LIMIT:
                text, truncated = text[:PDF_TEXT_LIMIT], True
        return RenderedPage(number, png, width, height, text, truncated)
    finally:
        page.close()


def _encode_png(bitmap: pdfium.PdfBitmap) -> bytes:
    """PNG from a PDFium bitmap rendered with rev_byteorder (RGB/RGBA/gray rows)."""
    channels = bitmap.n_channels
    color_type = {1: 0, 3: 2, 4: 6}[channels]
    width, height, stride = bitmap.width, bitmap.height, bitmap.stride
    buffer = memoryview(bitmap.buffer).cast("B")
    row = width * channels
    raw = b"".join(b"\x00" + buffer[y * stride : y * stride + row].tobytes() for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
