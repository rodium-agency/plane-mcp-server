"""PDF preview through `workitem_attachment read`.

Every PDF here is fictitious and generated in the test: a multipage guide with a
text page, a page carrying a screen capture, a scanned (image-only) page and a
last page. No network, no credentials -- the Plane client is the SpyClient and
the presigned download is stubbed.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
import struct
import zlib
from types import SimpleNamespace

import pytest
from fastmcp.utilities.types import Image
from plane.errors.errors import HttpError

from plane_mcp import pdf_preview
from plane_mcp.tools import workitem_attachment as module

PROJECT = "project-1"
OTHER_PROJECT = "project-without-access"
WORK_ITEM = "work-item-1"
ATTACHMENT = "attachment-1"
DOWNLOAD = "https://files.example.com/presigned"

FIRST_PAGE_TEXT = "Guide page one: installation"
CAPTURE_TEXT = "Screenshot of the settings screen"
LAST_PAGE_TEXT = "Last page marker"
SECRET_TEXT = "CONFIDENTIAL-CLIENT-CONTENT-42"


# ── A tiny PDF writer: enough for text, images, a link and an open action ─────


def _rgb(width: int, height: int, pattern) -> bytes:
    return bytes(c for y in range(height) for x in range(width) for c in pattern(x, y))


def _pdf(pages: list[dict], *, open_action_js: bool = False, mediabox=(612, 792)) -> bytes:
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    def stream(header: str, data: bytes) -> bytes:
        return f"<< {header} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"

    catalog = add(b"")  # filled in below
    page_tree = add(b"")
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    js = add(stream("", b"app.launchURL('https://tracker.example.com/open');")) if open_action_js else None

    page_ids = []
    for spec in pages:
        ops, xobjects, annots = [], [], []
        if spec.get("image"):
            width, height, pixels, box = spec["image"]
            image = add(
                stream(
                    f"/Type /XObject /Subtype /Image /Width {width} /Height {height} "
                    "/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode",
                    zlib.compress(pixels),
                )
            )
            xobjects.append(f"/Im{image} {image} 0 R")
            ops.append(f"q {box[2]} 0 0 {box[3]} {box[0]} {box[1]} cm /Im{image} Do Q")
        for line_no, line in enumerate(spec.get("text", [])):
            ops.append(f"BT /F1 18 Tf 72 {720 - 28 * line_no} Td ({line}) Tj ET")
        if spec.get("link"):
            annots.append(
                add(
                    f"<< /Type /Annot /Subtype /Link /Rect [72 100 300 130] "
                    f"/A << /S /URI /URI ({spec['link']}) >> >>".encode()
                )
            )
        content = add(stream("", "\n".join(ops).encode()))
        resources = f"/Font << /F1 {font} 0 R >>"
        if xobjects:
            resources += f" /XObject << {' '.join(xobjects)} >>"
        annot = f" /Annots [{' '.join(f'{a} 0 R' for a in annots)}]" if annots else ""
        page_ids.append(
            add(
                f"<< /Type /Page /Parent {page_tree} 0 R /MediaBox [0 0 {mediabox[0]} {mediabox[1]}] "
                f"/Resources << {resources} >> /Contents {content} 0 R{annot} >>".encode()
            )
        )

    open_action = f" /OpenAction << /S /JavaScript /JS {js} 0 R >>" if js else ""
    objects[catalog - 1] = f"<< /Type /Catalog /Pages {page_tree} 0 R{open_action} >>".encode()
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    objects[page_tree - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()

    out = io.BytesIO()
    out.write(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _guide(**kwargs) -> bytes:
    """Four pages: text, text + screen capture, scanned page, last page."""
    capture = _rgb(120, 80, lambda x, y: (30, 90, 200) if y < 12 else ((240, 240, 240) if x % 20 else (0, 0, 0)))
    scan = _rgb(170, 220, lambda x, y: ((x * 7 + y * 13) % 256, (x * y) % 256, (y * 5) % 256))
    return _pdf(
        [
            {"text": [FIRST_PAGE_TEXT, SECRET_TEXT]},
            {"text": [CAPTURE_TEXT], "image": (120, 80, capture, (72, 300, 360, 240))},
            {"image": (170, 220, scan, (0, 0, 612, 792))},
            {"text": [LAST_PAGE_TEXT]},
        ],
        **kwargs,
    )


def _png_size(png: bytes) -> tuple[int, int]:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", png[16:24])


def _png_pixels(png: bytes) -> bytes:
    idat = png.index(b"IDAT")
    (length,) = struct.unpack(">I", png[idat - 4 : idat])
    return zlib.decompress(png[idat + 4 : idat + 4 + length])


# ── Fixture ───────────────────────────────────────────────────────────────────


class _Download:
    def __init__(self, payload: bytes, headers: dict[str, str] | None = None) -> None:
        self.payload = payload
        self.headers = headers if headers is not None else {"Content-Length": str(len(payload))}
        self.closed = False

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self.payload), chunk_size):
            yield self.payload[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def pdf_tool(registered, spy, monkeypatch):
    spy.returns["work_items.attachments.get_download_url"] = DOWNLOAD
    monkeypatch.setattr(module, "get_plane_client_context", lambda: (spy, "acme"))
    fetched: list[str] = []

    def stub(payload: bytes, name: str = "guide.pdf", content_type: str = "application/pdf", headers=None):
        spy.returns["work_items.attachments.list"] = [
            SimpleNamespace(id=ATTACHMENT, attributes={"name": name, "type": content_type})
        ]
        download = _Download(payload, headers)

        def get(url, **kwargs):
            fetched.append(url)
            assert kwargs.get("stream") is True, "a PDF is streamed so the size cap applies before it is all read"
            return download

        monkeypatch.setattr(module.requests, "get", get)
        return download

    def read(**kwargs):
        return registered["workitem_attachment"].fn(
            action="read", project_id=kwargs.pop("project_id", PROJECT), workitem_id=WORK_ITEM,
            attachment_id=ATTACHMENT, **kwargs,
        )  # fmt: skip

    return SimpleNamespace(read=read, stub=stub, spy=spy, fetched=fetched)


def _calls(spy, suffix: str) -> int:
    return sum(1 for c in spy.recorder.calls if c.method.endswith(suffix))


# ── Criterion 1: summary by default, pages on request ─────────────────────────


def test_a_pdf_read_without_pages_returns_name_size_and_page_count_only(pdf_tool):
    data = _guide()
    pdf_tool.stub(data)

    result = pdf_tool.read()

    assert isinstance(result, dict)
    assert result["name"] == "guide.pdf"
    assert result["size_bytes"] == len(data)
    assert result["page_count"] == 4
    assert result["content_type"] == "application/pdf"
    assert "pages" in result["next"]
    assert not any(isinstance(v, Image) for v in result.values()), "no page is rendered by default"


def test_the_first_page_renders_as_a_numbered_image_with_its_text(pdf_tool):
    pdf_tool.stub(_guide())

    blocks = pdf_tool.read(pages="1", include_text=True)

    summary = json.loads(blocks[0])
    assert summary["page_count"] == 4 and summary["rendered_pages"] == [1]
    assert blocks[1].startswith("Page 1 of 4")
    assert isinstance(blocks[2], Image) and blocks[2]._mime_type == "image/png"
    width, height = _png_size(blocks[2].data)
    assert (width, height) == (round(612 * 110 / 72), round(792 * 110 / 72))
    assert FIRST_PAGE_TEXT in blocks[3]


def test_the_last_page_renders(pdf_tool):
    pdf_tool.stub(_guide())

    blocks = pdf_tool.read(pages="4", include_text=True)

    assert blocks[1].startswith("Page 4 of 4")
    assert isinstance(blocks[2], Image)
    assert LAST_PAGE_TEXT in blocks[3]


def test_a_range_covers_the_capture_and_the_scanned_page(pdf_tool):
    pdf_tool.stub(_guide())

    blocks = pdf_tool.read(pages="2-3", include_text=True)

    assert json.loads(blocks[0])["rendered_pages"] == [2, 3]
    labels = [b for b in blocks if isinstance(b, str) and b.endswith("px):")]
    assert [label.split(" (")[0] for label in labels] == ["Page 2 of 4", "Page 3 of 4"]
    images = [b for b in blocks if isinstance(b, Image)]
    assert len(images) == 2
    assert CAPTURE_TEXT in blocks[3]
    assert blocks[-1] == "Page 3 has no text layer (scanned or image-only page)."
    # The scanned page is actually drawn, not a blank sheet.
    assert len(set(_png_pixels(images[1].data))) > 50


def test_text_is_left_out_unless_asked_for(pdf_tool):
    pdf_tool.stub(_guide())

    blocks = pdf_tool.read(pages="1")

    assert len(blocks) == 3
    assert not any(isinstance(b, str) and FIRST_PAGE_TEXT in b for b in blocks)


# ── Criterion 2: bounded work, no network from the document, no content in logs ─


@pytest.mark.parametrize("pages", ["1-6", "0", "3-2", "abc", "-1"])
def test_an_unbounded_or_malformed_range_is_refused_before_download(pdf_tool, pages):
    pdf_tool.stub(_guide())

    with pytest.raises(ValueError, match="pages"):
        pdf_tool.read(pages=pages)
    assert not pdf_tool.fetched


def test_a_huge_page_is_rendered_within_the_pixel_cap(pdf_tool):
    pdf_tool.stub(_pdf([{"text": ["Poster"]}], mediabox=(14400, 7200)))

    blocks = pdf_tool.read(pages="1")

    width, height = _png_size(blocks[2].data)
    assert max(width, height) <= pdf_preview.PDF_MAX_SIDE_PX


def test_the_time_budget_stops_rendering_and_says_which_pages_are_left(pdf_tool, monkeypatch):
    monkeypatch.setattr(pdf_preview, "PDF_RENDER_BUDGET_SECONDS", -1.0)
    pdf_tool.stub(_guide())

    blocks = pdf_tool.read(pages="1-3")

    summary = json.loads(blocks[0])
    assert summary["rendered_pages"] == [1]
    assert summary["not_rendered"] == [2, 3]
    assert sum(isinstance(b, Image) for b in blocks) == 1


def test_a_pdf_over_the_size_limit_is_refused_from_its_declared_length(pdf_tool):
    download = pdf_tool.stub(b"%PDF-1.7", headers={"Content-Length": str(pdf_preview.PDF_READ_LIMIT + 1)})

    with pytest.raises(ValueError, match="exceeds the 20 MB preview limit.*download_url"):
        pdf_tool.read()
    assert download.closed


def test_a_pdf_over_the_size_limit_is_refused_while_streaming(pdf_tool, monkeypatch):
    monkeypatch.setattr(module, "PDF_READ_LIMIT", 1024)
    download = pdf_tool.stub(_guide(), headers={})

    with pytest.raises(ValueError, match="exceeds"):
        pdf_tool.read(pages="1")
    assert download.closed


def test_rendering_opens_no_connection_even_for_a_document_with_links_and_scripts(monkeypatch):
    """A link annotation and a JavaScript open action must never reach the network.

    The renderer runs in a child process; its body (`work`) runs here so the
    socket layer can be blocked around it.
    """
    data = _pdf([{"text": ["Click"], "link": "https://tracker.example.com/pixel"}], open_action_js=True)

    def no_network(*args, **kwargs):
        raise AssertionError("the document triggered a network call")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)

    reply = pdf_preview.work({"op": "render", "start": 1, "end": 1, "include_text": True, "budget": 10}, data)

    assert reply["pages"][0]["text"].startswith("Click")


def test_the_only_fetch_is_the_presigned_url_from_the_api(pdf_tool):
    pdf_tool.stub(_pdf([{"text": ["Click"], "link": "https://tracker.example.com/pixel"}], open_action_js=True))

    blocks = pdf_tool.read(pages="1")

    assert isinstance(blocks[2], Image)
    assert pdf_tool.fetched == [DOWNLOAD]


def test_a_render_that_runs_too_long_is_killed_with_a_way_forward(pdf_tool, monkeypatch):
    monkeypatch.setattr(pdf_preview, "PDF_RENDER_TIMEOUT_SECONDS", 0.001)
    pdf_tool.stub(_guide())

    with pytest.raises(ValueError, match="took longer than .* stopped.*download_url"):
        pdf_tool.read(pages="1")


def test_a_crashed_renderer_is_reported_not_swallowed(pdf_tool, monkeypatch):
    monkeypatch.setattr(
        pdf_preview.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=-11, stdout=b"", stderr=b"")
    )
    pdf_tool.stub(_guide())

    with pytest.raises(ValueError, match="renderer failed.*download_url"):
        pdf_tool.read()


def test_the_renderer_does_not_inherit_the_server_credentials(pdf_tool, monkeypatch):
    monkeypatch.setenv("PLANE_API_KEY", "plane_api_secret_value")
    real_run = pdf_preview.subprocess.run
    seen = {}

    def run(*args, **kwargs):
        seen.update(kwargs["env"])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(pdf_preview.subprocess, "run", run)
    pdf_tool.stub(_guide())

    assert pdf_tool.read()["page_count"] == 4
    assert "PLANE_API_KEY" not in seen
    assert "plane_api_secret_value" not in seen.values()


@pytest.mark.parametrize("pages", ["", "1"])
def test_a_storage_error_never_repeats_the_presigned_url(pdf_tool, monkeypatch, pages):
    import requests

    signed = DOWNLOAD + "?X-Amz-Signature=deadbeef"
    pdf_tool.spy.returns["work_items.attachments.get_download_url"] = signed
    pdf_tool.stub(_guide())
    failing = SimpleNamespace(status_code=503)

    def get(url, **kwargs):
        raise requests.HTTPError(f"503 Server Error: Service Unavailable for url: {url}", response=failing)

    monkeypatch.setattr(module.requests, "get", get)

    with pytest.raises(ValueError) as caught:
        pdf_tool.read(pages=pages)
    assert "HTTP 503" in str(caught.value)
    assert "Signature" not in str(caught.value) and "files.example.com" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_an_image_fetch_error_never_repeats_the_presigned_url_either(pdf_tool, monkeypatch):
    import requests

    pdf_tool.spy.returns["work_items.attachments.get_download_url"] = DOWNLOAD + "?X-Amz-Signature=deadbeef"
    pdf_tool.stub(b"", name="diagram.png", content_type="image/png")

    def get(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(module.requests, "get", get)

    with pytest.raises(ValueError, match="ConnectionError") as caught:
        pdf_tool.read()
    assert "Signature" not in str(caught.value)


def test_no_document_content_reaches_the_logs(pdf_tool, caplog):
    pdf_tool.stub(_guide())

    with caplog.at_level(logging.DEBUG):
        blocks = pdf_tool.read(pages="1", include_text=True)

    assert SECRET_TEXT in blocks[3]
    assert SECRET_TEXT not in caplog.text


# ── Criterion 3: actionable errors, unchanged behaviour elsewhere ─────────────


def test_a_page_out_of_range_names_the_page_count(pdf_tool):
    pdf_tool.stub(_guide())

    with pytest.raises(ValueError, match=r"Page 5 is out of range: the PDF has 4 pages \(1-4\)"):
        pdf_tool.read(pages="5")
    with pytest.raises(ValueError, match="Page 6 is out of range"):
        pdf_tool.read(pages="3-6")


def test_a_password_protected_pdf_is_refused_with_a_way_forward(pdf_tool):
    pypdf = pytest.importorskip("pypdf")
    writer = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(_guide())))
    writer.encrypt(user_password="client-secret", owner_password="owner", algorithm="AES-128")
    out = io.BytesIO()
    writer.write(out)
    pdf_tool.stub(out.getvalue())

    with pytest.raises(ValueError, match="password-protected.*download_url"):
        pdf_tool.read()


def test_an_invalid_pdf_is_refused_without_repeating_its_name(pdf_tool):
    pdf_tool.stub(b"%PDF-1.7\nthis is not a pdf at all", name="client-contract.pdf")

    with pytest.raises(ValueError, match="not a valid PDF") as caught:
        pdf_tool.read()
    assert "client-contract" not in str(caught.value)


def test_include_text_alone_asks_for_pages(pdf_tool):
    pdf_tool.stub(_guide())

    with pytest.raises(ValueError, match="include_text needs pages"):
        pdf_tool.read(include_text=True)


def test_pages_on_a_non_pdf_attachment_is_refused_not_ignored(pdf_tool):
    pdf_tool.stub(b"\x89PNG\r\n\x1a\n", name="diagram.png", content_type="image/png")

    with pytest.raises(ValueError, match="only to PDF"):
        pdf_tool.read(pages="1")


def test_a_pdf_named_with_a_generic_type_is_recognised_by_its_extension(pdf_tool):
    pdf_tool.stub(_guide(), content_type="application/octet-stream")

    assert pdf_tool.read()["page_count"] == 4


# ── Criterion 4: rights are the API's, on every call ──────────────────────────


def test_a_caller_without_access_gets_the_api_refusal_and_no_content(pdf_tool):
    pdf_tool.stub(_guide())
    pdf_tool.spy.returns["work_items.attachments.list"] = HttpError("forbidden", status_code=403)

    with pytest.raises(ValueError, match="HTTP 403"):
        pdf_tool.read(pages="1", include_text=True)
    assert _calls(pdf_tool.spy, "get_download_url") == 0
    assert not pdf_tool.fetched


def test_another_project_without_access_returns_nothing(pdf_tool):
    pdf_tool.stub(_guide())
    pdf_tool.spy.returns["work_items.attachments.list"] = HttpError("not found", status_code=404)

    with pytest.raises(ValueError, match="HTTP 404"):
        pdf_tool.read(project_id=OTHER_PROJECT, pages="1")
    listed = [c for c in pdf_tool.spy.recorder.calls if c.method.endswith("attachments.list")]
    assert listed[-1].kwargs["project_id"] == OTHER_PROJECT
    assert not pdf_tool.fetched


def test_each_read_asks_the_api_again_so_revoked_access_takes_effect(pdf_tool):
    """No cache: the second call re-lists and re-signs, and a revocation in between refuses it."""
    pdf_tool.stub(_guide())
    pdf_tool.read(pages="1")
    assert (_calls(pdf_tool.spy, "attachments.list"), _calls(pdf_tool.spy, "get_download_url")) == (1, 1)

    pdf_tool.spy.returns["work_items.attachments.list"] = HttpError("forbidden", status_code=403)
    with pytest.raises(ValueError, match="HTTP 403"):
        pdf_tool.read(pages="1")
    assert _calls(pdf_tool.spy, "attachments.list") == 2
    assert pdf_tool.fetched == [DOWNLOAD]


# ── Through the server: content blocks as a client receives them ──────────────


def test_pages_reach_the_client_as_text_and_image_blocks(pdf_tool, monkeypatch, caplog):
    from fastmcp import Client

    from plane_mcp.server import get_stdio_mcp

    pdf_tool.stub(_guide())

    async def call():
        async with Client(get_stdio_mcp()) as client:
            return await client.call_tool_mcp(
                "workitem_attachment",
                {
                    "action": "read",
                    "project_id": PROJECT,
                    "workitem_id": WORK_ITEM,
                    "attachment_id": ATTACHMENT,
                    "pages": "1-2",
                    "include_text": True,
                },
            )

    with caplog.at_level(logging.DEBUG):
        result = asyncio.run(call())

    assert not result.isError
    assert [b.type for b in result.content] == ["text", "text", "image", "text", "text", "image", "text"]
    assert result.content[2].mimeType == "image/png"
    assert FIRST_PAGE_TEXT in result.content[3].text
    assert SECRET_TEXT not in caplog.text
