"""Bounded, offline preview of a PDF attachment.

`workitem_attachment read` hands the bytes of a PDF here once the Plane API has
authorised the caller and the payload has been fetched under `PDF_READ_LIMIT`.

The work runs in a short-lived child process (`python -I -m plane_mcp.pdf_preview`)
that is killed after `PDF_RENDER_TIMEOUT_SECONDS`, so opening or drawing a hostile
page cannot hold the server, and a PDFium crash cannot take it down. The child
gets the PDF on stdin and an environment without the server's credentials, and
answers on stdout. Everything happens in memory -- PDFium reads from a byte
buffer, pages are encoded to PNG with the standard library -- so no temporary
file is ever written and there is nothing left to clean up.

PDFium is used without its form environment: no JavaScript, no XFA, no
annotation actions, and it never resolves a link or a remote resource named
inside the document. Nothing here logs document content.

Library: pypdfium2 (Apache-2.0 / BSD-3-Clause, PDFium BSD-3-Clause).
"""

from __future__ import annotations

import base64
import json
import os
import struct
import subprocess
import sys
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
PDF_RENDER_BUDGET_SECONDS = 15.0  # no new page is started past this; pages done so far are returned
PDF_RENDER_TIMEOUT_SECONDS = 25.0  # the child process is killed past this, whatever it is doing
PDF_TEXT_LIMIT = 20_000  # characters of extracted text per page

# Only what an interpreter needs: the server's credentials stay in the server.
_CHILD_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR")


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


# ── In the parent: one child process per call ─────────────────────────────────


def page_count(data: bytes) -> int:
    return _run_child({"op": "count"}, data)["page_count"]


def render(data: bytes, start: int, end: int, *, include_text: bool = False) -> PdfPreview:
    """Render pages start..end (1-based, inclusive) of `data`."""
    reply = _run_child(
        {
            "op": "render",
            "start": start,
            "end": end,
            "include_text": include_text,
            "budget": PDF_RENDER_BUDGET_SECONDS,
        },
        data,
    )
    pages = [
        RenderedPage(
            number=p["number"],
            png=base64.b64decode(p["png"]),
            width=p["width"],
            height=p["height"],
            text=p["text"],
            text_truncated=p["text_truncated"],
        )
        for p in reply["pages"]
    ]
    return PdfPreview(page_count=reply["page_count"], pages=pages, skipped=reply["skipped"])


def _run_child(request: dict, data: bytes) -> dict:
    header = json.dumps(request).encode() + b"\n"
    env = {key: os.environ[key] for key in _CHILD_ENV_KEYS if key in os.environ}
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-m", "plane_mcp.pdf_preview"],
            input=header + data,
            capture_output=True,  # the child's stderr is dropped, never logged: it may describe the document
            timeout=PDF_RENDER_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PdfPreviewError(
            f"Rendering took longer than {PDF_RENDER_TIMEOUT_SECONDS:.0f} s and was stopped. "
            "Request fewer pages, or use the download_url action."
        ) from None
    try:
        reply = json.loads(completed.stdout)
    except ValueError:
        reply = None
    if completed.returncode != 0 or not isinstance(reply, dict):
        raise PdfPreviewError("The PDF could not be rendered (the renderer failed). Use the download_url action.")
    if "error" in reply:
        raise PdfPreviewError(reply["error"])
    return reply


# ── In the child ──────────────────────────────────────────────────────────────


def work(request: dict, data: bytes) -> dict:
    """Serve one request; PdfPreviewError becomes {"error": message}."""
    try:
        doc = _open(data)
    except PdfPreviewError as exc:
        return {"error": str(exc)}
    try:
        count = len(doc)
        if request["op"] == "count":
            return {"page_count": count}
        start, end = request["start"], request["end"]
        if count == 0:
            return {"error": "The PDF has no pages."}
        if start > count or end > count:
            return {
                "error": f"Page {end if start <= count else start} is out of range: the PDF has {count} page"
                f"{'s' if count != 1 else ''} (1-{count})."
            }
        deadline = time.monotonic() + float(request["budget"])
        pages, skipped = [], []
        for number in range(start, end + 1):
            if pages and time.monotonic() > deadline:
                skipped = list(range(number, end + 1))
                break
            page = _render_page(doc, number, bool(request["include_text"]))
            pages.append(
                {
                    "number": page.number,
                    "png": base64.b64encode(page.png).decode("ascii"),
                    "width": page.width,
                    "height": page.height,
                    "text": page.text,
                    "text_truncated": page.text_truncated,
                }
            )
        return {"page_count": count, "pages": pages, "skipped": skipped}
    finally:
        doc.close()


def main() -> None:
    stream = sys.stdin.buffer
    request = json.loads(stream.readline())
    reply = work(request, stream.read())
    sys.stdout.write(json.dumps(reply))
    sys.stdout.flush()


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


if __name__ == "__main__":
    main()
