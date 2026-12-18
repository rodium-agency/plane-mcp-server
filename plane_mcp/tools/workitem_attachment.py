"""Files attached to a work item.

`read` returns an image or text inline for the model, and previews a PDF: its
name, size and page count by default, a few pages as numbered images (plus their
text) on request. `download_url` returns a presigned link for everything else.
The return union must stay intact -- the image channel is lost if this ever
collapses to a string.

Every `read` goes back to the Plane API with the caller's own client -- metadata,
then a fresh presigned URL -- so a caller who lost access gets the API's refusal.
Nothing is cached between calls.
"""

from __future__ import annotations

import json
import mimetypes
import os
from typing import Any, Literal
from urllib.parse import urlparse

import requests
from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from plane.errors.errors import HttpError

from plane_mcp.attachments import (
    HTTP_TIMEOUT,
    IMAGE_READ_LIMIT,
    READABLE_IMAGE_TYPES,
    READABLE_TEXT_TYPES,
    TEXT_READ_LIMIT,
    UPLOAD_SIZE_LIMIT,
    attachment_to_dict,
    fetch_validated_get,
)
from plane_mcp.client import get_plane_client_context
from plane_mcp.pdf_preview import (
    PDF_MAX_PAGES_PER_CALL,
    PDF_READ_LIMIT,
    PdfPreviewError,
    page_count,
    parse_pages,
    render,
)
from plane_mcp.toolkit import Action, build_annotations, build_description, missing, needs

NAME = "workitem_attachment"
TITLE = "Work item attachments"

ACTIONS = (
    Action("list", ("project_id", "workitem_id"), read=True),
    Action(
        "read",
        ("project_id", "workitem_id", "attachment_id"),
        ("pages", "include_text"),
        note="returns images and text inline; a PDF returns name, size and page_count, and pages renders "
        "a page or short range as numbered images; use download_url for anything else",
        read=True,
    ),
    Action("download_url", ("project_id", "workitem_id", "attachment_id"), read=True),
    Action("upload_from_url", ("project_id", "workitem_id", "url"), ("name",), open_world=True),
    Action("delete", ("project_id", "workitem_id", "attachment_id"), destructive=True),
)

FOOTER = (
    f"read supports PNG/JPEG/GIF/WEBP up to {IMAGE_READ_LIMIT // 1024 // 1024} MB, "
    f"TXT/MD/CSV/HTML/XML/YAML/JSON up to {TEXT_READ_LIMIT // 1024 // 1024} MB "
    f"and PDF up to {PDF_READ_LIMIT // 1024 // 1024} MB. For a PDF, pages is a 1-based page or range such as "
    f"'3' or '2-4', at most {PDF_MAX_PAGES_PER_CALL} pages per call; include_text=true adds each rendered "
    "page's text layer. "
    "Get attachment_id from the list action. upload_from_url fetches the file server-side, so "
    "the URL must be reachable without authentication and must not resolve to a private address."
)

PDF_TYPE = "application/pdf"

LEGACY = {
    "list_work_item_attachments": "list",
    "read_work_item_attachment": "read",
    "get_work_item_attachment_download_url": "download_url",
    "upload_work_item_attachment_from_url": "upload_from_url",
    "delete_work_item_attachment": "delete",
}


def _find(client, workspace_slug: str, project_id: str, workitem_id: str, attachment_id: str):
    """Locate attachment metadata. The retrieve endpoint returns bytes, so list instead."""
    try:
        attachments = client.work_items.attachments.list(
            workspace_slug=workspace_slug, project_id=project_id, work_item_id=workitem_id
        )
    except HttpError as exc:
        raise ValueError(f"Failed to fetch attachment metadata: HTTP {exc.status_code} - {exc.response}") from exc
    attachment = next((a for a in attachments if a.id == attachment_id), None)
    if attachment is None:
        raise ValueError(f"Attachment {attachment_id!r} not found on work item {workitem_id!r}")
    return attachment


def _download_url(client, workspace_slug: str, project_id: str, workitem_id: str, attachment_id: str) -> str:
    try:
        return client.work_items.attachments.get_download_url(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=workitem_id,
            attachment_id=attachment_id,
        )
    except HttpError as exc:
        raise ValueError(f"Failed to get download URL: HTTP {exc.status_code} - {exc.response}") from exc


def _read(
    client,
    workspace_slug: str,
    project_id: str,
    workitem_id: str,
    attachment_id: str,
    pages: str = "",
    include_text: bool = False,
):
    attachment = _find(client, workspace_slug, project_id, workitem_id, attachment_id)
    attrs = attachment.attributes or {}
    name = attrs.get("name") or attachment_id
    content_type = attrs.get("type") or ""
    if not content_type or content_type == "application/octet-stream":
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"

    if content_type == PDF_TYPE:
        return _read_pdf(client, workspace_slug, project_id, workitem_id, attachment_id, name, pages, include_text)
    if pages or include_text:
        raise ValueError(f"pages and include_text apply only to PDF attachments; this one is {content_type!r}.")

    is_image = content_type in READABLE_IMAGE_TYPES
    is_text = content_type in READABLE_TEXT_TYPES
    if not is_image and not is_text:
        raise ValueError(
            f"Unsupported content type {content_type!r} for file {name!r}. Supported: "
            "PNG/JPEG/GIF/WEBP (images), TXT/MD/CSV/HTML/XML/YAML/JSON (text) and PDF. "
            "For Office documents and other files use the download_url action."
        )

    url = _download_url(client, workspace_slug, project_id, workitem_id, attachment_id)
    try:
        response = requests.get(url, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise _fetch_failure(exc) from None

    payload = response.content
    limit = IMAGE_READ_LIMIT if is_image else TEXT_READ_LIMIT
    if len(payload) > limit:
        raise ValueError(
            f"{name!r} is {len(payload) / 1024 / 1024:.1f} MB, which exceeds the "
            f"{limit // 1024 // 1024} MB limit. Use the download_url action instead."
        )
    if is_image:
        # FastMCP Image(format=X) sets the MIME type to "image/X", so strip the prefix.
        return Image(data=payload, format=content_type.removeprefix("image/"))
    return payload.decode("utf-8", errors="replace")


def _fetch_failure(exc: requests.RequestException) -> ValueError:
    """A fetch error that never repeats the presigned URL: requests puts it in its messages,
    and a tool error reaches both the caller and the server logs."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    detail = f"HTTP {status}" if status else type(exc).__name__
    return ValueError(f"Failed to fetch attachment content: {detail}")


def _fetch_pdf(url: str) -> bytes:
    """The PDF at a presigned URL, refused as soon as it is known to exceed PDF_READ_LIMIT."""
    too_large = ValueError(
        f"The PDF exceeds the {PDF_READ_LIMIT // 1024 // 1024} MB preview limit. Use the download_url action instead."
    )
    try:
        response = requests.get(url, timeout=HTTP_TIMEOUT, stream=True)
    except requests.RequestException as exc:
        raise _fetch_failure(exc) from None
    try:
        response.raise_for_status()
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > PDF_READ_LIMIT:
            raise too_large
        payload = bytearray()
        for chunk in response.iter_content(chunk_size=256 * 1024):
            payload += chunk
            if len(payload) > PDF_READ_LIMIT:
                raise too_large
        return bytes(payload)
    except requests.RequestException as exc:
        raise _fetch_failure(exc) from None
    finally:
        response.close()


def _read_pdf(
    client,
    workspace_slug: str,
    project_id: str,
    workitem_id: str,
    attachment_id: str,
    name: str,
    pages: str,
    include_text: bool,
):
    """Summary by default; a few rendered pages only when `pages` names them."""
    if include_text and not pages:
        raise ValueError("include_text needs pages: name the page or range whose text you want, e.g. pages='1'.")
    try:
        span = parse_pages(pages) if pages else None
    except PdfPreviewError as exc:
        raise ValueError(str(exc)) from None

    url = _download_url(client, workspace_slug, project_id, workitem_id, attachment_id)
    data = _fetch_pdf(url)
    try:
        if span is None:
            return {
                "attachment_id": attachment_id,
                "name": name,
                "content_type": PDF_TYPE,
                "size_bytes": len(data),
                "page_count": page_count(data),
                "next": f"pass pages='1' or a range such as '2-4' (at most {PDF_MAX_PAGES_PER_CALL}) to render pages; "
                "add include_text=true for their text",
            }
        preview = render(data, *span, include_text=include_text)
    except PdfPreviewError as exc:
        raise ValueError(str(exc)) from None

    rendered = [p.number for p in preview.pages]
    summary = {
        "attachment_id": attachment_id,
        "name": name,
        "size_bytes": len(data),
        "page_count": preview.page_count,
        "rendered_pages": rendered,
    }
    if preview.skipped:
        summary["not_rendered"] = preview.skipped
        summary["note"] = "time budget reached; request the remaining pages in another call"
    blocks: list[Any] = [json.dumps(summary, ensure_ascii=False, separators=(",", ":"))]
    for page in preview.pages:
        blocks.append(f"Page {page.number} of {preview.page_count} ({page.width}x{page.height} px):")
        blocks.append(Image(data=page.png, format="png"))
        if page.text is not None:
            if page.text.strip():
                cut = " [truncated]" if page.text_truncated else ""
                blocks.append(f"Text of page {page.number}{cut}:\n{page.text}")
            else:
                blocks.append(f"Page {page.number} has no text layer (scanned or image-only page).")
    return blocks


def _upload(client, workspace_slug: str, project_id: str, workitem_id: str, url: str, name: str):
    try:
        response = fetch_validated_get(url, max_bytes=UPLOAD_SIZE_LIMIT)
        response.raise_for_status()
    except ValueError as exc:
        raise ValueError(f"Failed to fetch file from {url!r}: {exc}") from exc

    declared = response.headers.get("Content-Length")
    payload = response.content
    size = max(int(declared) if declared else 0, len(payload))
    if size > UPLOAD_SIZE_LIMIT:
        raise ValueError(
            f"File at {url!r} is too large ({size // 1024 // 1024} MB). Maximum allowed "
            f"size is {UPLOAD_SIZE_LIMIT // 1024 // 1024} MB."
        )

    filename = name or os.path.basename(urlparse(url).path.rstrip("/")) or "attachment"
    raw_type = response.headers.get("Content-Type", "")
    content_type = raw_type.split(";")[0].strip() if raw_type else ""
    if not content_type or content_type == "application/octet-stream":
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    try:
        attachment = client.work_items.attachments.upload_from_bytes(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=workitem_id,
            file_bytes=payload,
            name=filename,
            content_type=content_type,
        )
    except HttpError as exc:
        raise ValueError(f"Failed to upload attachment: HTTP {exc.status_code} - {exc.response}") from exc
    return attachment_to_dict(attachment, workspace_slug)


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Files attached to a work item.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def workitem_attachment(
        action: Literal["list", "read", "download_url", "upload_from_url", "delete"],
        project_id: str = "",
        workitem_id: str = "",
        attachment_id: str = "",
        url: str = "",
        name: str = "",
        pages: str = "",
        include_text: bool = False,
    ) -> Image | list[dict[str, Any]] | list[Any] | dict[str, Any] | str | None:
        client, workspace_slug = get_plane_client_context()

        if error := needs(action, project_id=project_id, workitem_id=workitem_id):
            return error

        if action == "list":
            attachments = client.work_items.attachments.list(
                workspace_slug=workspace_slug, project_id=project_id, work_item_id=workitem_id
            )
            return [attachment_to_dict(a, workspace_slug) for a in attachments]

        if action == "upload_from_url":
            if not url:
                return missing(action, "url")
            return _upload(client, workspace_slug, project_id, workitem_id, url, name)

        if not attachment_id:
            return missing(action, "attachment_id")

        if action == "read":
            return _read(client, workspace_slug, project_id, workitem_id, attachment_id, pages, include_text)

        if action == "download_url":
            attachment = _find(client, workspace_slug, project_id, workitem_id, attachment_id)
            attrs = attachment.attributes or {}
            return {
                "download_url": _download_url(client, workspace_slug, project_id, workitem_id, attachment_id),
                "attachment_id": attachment_id,
                "name": attrs.get("name") or attachment_id,
            }

        client.work_items.attachments.delete(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=workitem_id,
            attachment_id=attachment_id,
        )
        return None
