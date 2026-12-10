# ---
# co_authored_by:
#   - @thiswillbeyourgithub
#     pull_request: https://github.com/open-webui/oikb/pull/61
# ---

"""Zotero connector - sync PDF and HTML snapshot text from a Zotero library.

Auth via ZOTERO_LIBRARY_ID, ZOTERO_API_KEY, and optional ZOTERO_LIBRARY_TYPE.
Source syntax: zotero:<collection>%%<subcollection>. Use bare zotero: for all
top-level collections and unfiled library items.

Multiple libraries in a single daemon
--------------------------------------
Embed a numeric library ID before the collection path to target a specific
library and resolve its credentials from per-library env vars:

    source: "zotero:123456:"              # all collections in library 123456
    source: "zotero:123456:Research%%ML"  # specific collection

Every ZOTERO_* env var supports a per-library override by appending the
library ID (e.g. ZOTERO_API_KEY_123456). The global var is the fallback:

    ZOTERO_API_KEY_123456      overrides  ZOTERO_API_KEY
    ZOTERO_LIBRARY_TYPE_123456 overrides  ZOTERO_LIBRARY_TYPE
    ZOTERO_CHECKSUM_123456     overrides  ZOTERO_CHECKSUM
    ZOTERO_INCLUDE_NOTES_123456           ZOTERO_INCLUDE_NOTES
    ZOTERO_INCLUDE_ANNOTATIONS_123456     ZOTERO_INCLUDE_ANNOTATIONS
    ZOTERO_EXCLUDE_123456                 ZOTERO_EXCLUDE
    ZOTERO_UNFILED_DIR_123456             ZOTERO_UNFILED_DIR
    ZOTERO_WEBDAV_URL_123456              ZOTERO_WEBDAV_URL
    ZOTERO_WEBDAV_USER_123456             ZOTERO_WEBDAV_USER
    ZOTERO_WEBDAV_PASSWORD_123456         ZOTERO_WEBDAV_PASSWORD
    ZOTERO_INCLUDE_HTML_123456            ZOTERO_INCLUDE_HTML
    ZOTERO_DOCLING_URL_123456             ZOTERO_DOCLING_URL
    ZOTERO_DOCLING_PARAMS_123456          ZOTERO_DOCLING_PARAMS
    ZOTERO_DOCLING_TIMEOUT_123456         ZOTERO_DOCLING_TIMEOUT
    ZOTERO_OUTPUT_FORMAT_123456           ZOTERO_OUTPUT_FORMAT
"""

from __future__ import annotations

import html
import hashlib
import io
import json
import math
import os
import re
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from oikb.connectors import (
    BaseConnector,
    ManifestEntry,
    SourceFileUnavailable,
    SourceFileUnreadable,
)
from oikb.connectors.web import _html_to_text

HIERARCHY_SEP = "%%"
# Largest HTML page read out of a zipped snapshot.
_MAX_HTML_BYTES = 50 * 1024 * 1024


def _zotero_env(key: str, library_id: str | None, default: str = "") -> str:
    """Return the per-library env var if set, otherwise the global one.

    Allows each Zotero source entry to be configured independently when
    multiple libraries are synced from a single daemon instance.
    """
    if library_id:
        value = os.environ.get(f"{key}_{library_id}")
        if value is not None:
            return value
    return os.environ.get(key, default)


@dataclass(frozen=True, slots=True)
class _ZoteroFile:
    item: dict[str, Any]
    attachment: dict[str, Any]
    notes: list[dict[str, Any]]
    annotations: list[dict[str, Any]]
    html: bool = False


class ZoteroConnector(BaseConnector):
    """Sync PDF and HTML snapshot attachments in Zotero collections as extracted text files."""

    def __init__(
        self,
        hierarchy: str | None = None,
        library_id: str | None = None,
        library_type: str | None = None,
        api_key: str | None = None,
        webdav_url: str | None = None,
        webdav_user: str | None = None,
        webdav_password: str | None = None,
    ):
        try:
            from pyzotero import zotero
        except ImportError as exc:
            raise ImportError(
                "Zotero connector requires pyzotero and pymupdf. "
                "Install with: pip install oikb[zotero]"
            ) from exc

        library_id = library_id or os.environ.get("ZOTERO_LIBRARY_ID", "")
        api_key = api_key or _zotero_env("ZOTERO_API_KEY", library_id)
        if not library_id or not api_key:
            raise ValueError(
                "Zotero credentials required. Set ZOTERO_LIBRARY_ID and ZOTERO_API_KEY."
            )

        self.hierarchy = hierarchy
        self._zot = zotero.Zotero(
            library_id,
            library_type or _zotero_env("ZOTERO_LIBRARY_TYPE", library_id, "user"),
            api_key,
        )
        self.include_notes = _zotero_env("ZOTERO_INCLUDE_NOTES", library_id).strip().lower() in {
            "1", "true", "yes", "on",
        }
        self.include_annotations = (
            _zotero_env("ZOTERO_INCLUDE_ANNOTATIONS", library_id).strip().lower()
            in {"1", "true", "yes", "on"}
        )
        self.checksum_mode = _zotero_env("ZOTERO_CHECKSUM", library_id, "version").strip().lower()
        if self.checksum_mode not in {"version", "content"}:
            raise ValueError("ZOTERO_CHECKSUM must be 'version' or 'content'.")
        self.exclude = [
            part.strip().strip("/")
            for part in _zotero_env("ZOTERO_EXCLUDE", library_id).split(",")
            if part.strip().strip("/")
        ]
        self.unfiled_dir = _zotero_env("ZOTERO_UNFILED_DIR", library_id, "_unfiled").strip("/")
        self.webdav_url = (webdav_url or _zotero_env("ZOTERO_WEBDAV_URL", library_id)).rstrip("/")
        self.webdav_user = webdav_user or _zotero_env("ZOTERO_WEBDAV_USER", library_id)
        self.webdav_password = webdav_password or _zotero_env("ZOTERO_WEBDAV_PASSWORD", library_id)
        self.include_html = _zotero_env("ZOTERO_INCLUDE_HTML", library_id).strip().lower() in {
            "1", "true", "yes", "on",
        }
        self.docling_url = _zotero_env("ZOTERO_DOCLING_URL", library_id).strip().rstrip("/")
        if self.docling_url:
            self._load_docling_settings(library_id)
        self.output_format = _zotero_env("ZOTERO_OUTPUT_FORMAT", library_id, "txt").strip().lower()
        if self.output_format not in {"txt", "md"}:
            raise ValueError("ZOTERO_OUTPUT_FORMAT must be 'txt' or 'md'.")
        if self.output_format == "md" and not self.docling_url:
            raise ValueError("ZOTERO_OUTPUT_FORMAT=md requires ZOTERO_DOCLING_URL.")
        self._ext = self.output_format
        self._files: dict[tuple[str, str], _ZoteroFile] = {}
        self._text_cache: dict[str, str] = {}
        self._snapshots: list[tuple[Any, ...]] = []

    def _load_docling_settings(self, library_id: str | None) -> None:
        """Check the Docling settings without contacting the server or echoing their values."""
        try:
            parts = urlsplit(self.docling_url)
            # httpx logs request URLs, so the URL must not carry credentials.
            valid = (
                parts.scheme in {"http", "https"}
                and bool(parts.hostname)
                and not (parts.username or parts.password or parts.query or parts.fragment)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "ZOTERO_DOCLING_URL must be an http(s) URL without credentials or query, "
                "such as http://docling:5001."
            )
        if self.checksum_mode == "content":
            # Content checksums extract every file on every sync.
            raise ValueError("ZOTERO_CHECKSUM=content cannot be used with ZOTERO_DOCLING_URL.")
        try:
            params = json.loads(_zotero_env("ZOTERO_DOCLING_PARAMS", library_id) or "{}")
        except ValueError:
            params = None
        if not isinstance(params, dict):
            raise ValueError("ZOTERO_DOCLING_PARAMS must be a JSON object.")
        self.docling_params: dict[str, Any] = params
        try:
            self.docling_timeout = float(_zotero_env("ZOTERO_DOCLING_TIMEOUT", library_id, "600"))
        except ValueError:
            self.docling_timeout = 0.0
        if not (math.isfinite(self.docling_timeout) and self.docling_timeout > 0):
            raise ValueError("ZOTERO_DOCLING_TIMEOUT must be a positive number of seconds.")

    def build_manifest(self) -> list[ManifestEntry]:
        collections = self._zot.everything(self._zot.collections())
        roots = self._roots(collections)
        if self.hierarchy:
            root = self._find(collections, None, self.hierarchy.split(HIERARCHY_SEP))
            if root is None:
                raise ValueError(f"Zotero collection path not found: {self.hierarchy}")
            work = [(root, "")]
        else:
            work = [(root, root["name"]) for root in roots]

        entries: list[ManifestEntry] = []
        for root, path in work:
            rel_path = "" if self.hierarchy else root["name"]
            if rel_path and any(
                rel_path == item or rel_path.startswith(f"{item}/") for item in self.exclude
            ):
                continue
            self._walk_collection(root["key"], collections, path, entries, rel_path)

        if (
            not self.hierarchy
            and self.unfiled_dir
            and not any(
                self.unfiled_dir == item or self.unfiled_dir.startswith(f"{item}/")
                for item in self.exclude
            )
        ):
            for item in self._zot.everything(self._zot.items()):
                if (
                    item.get("data", {}).get("itemType")
                    not in {"attachment", "note", "annotation"}
                    and not item.get("data", {}).get("collections")
                ):
                    self._add_item(item, self.unfiled_dir, entries)

        # Snapshots are named after every PDF, so they never change a PDF's filename.
        for path, item, attachment, notes, annotations in self._snapshots:
            title = item.get("data", {}).get("title", "Untitled")
            filename = self._unique_filename(path, self._filename(title, 0, self._ext))
            self._add_file(entries, path, filename, item, attachment, notes, annotations, html=True)

        entries.sort(key=lambda entry: entry.display_path)
        return entries

    def read_file(self, path: str, filename: str) -> bytes:
        file = self._files.get((path, filename))
        if not file:
            raise FileNotFoundError(f"Unknown Zotero file: {path}/{filename}")
        return self._file_text(file).encode("utf-8")

    def _walk_collection(
        self,
        collection_key: str,
        collections: list[dict[str, Any]],
        path: str,
        entries: list[ManifestEntry],
        rel_path: str,
    ) -> None:
        for item in self._zot.everything(self._zot.collection_items(collection_key)):
            self._add_item(item, path, entries)

        for child in collections:
            data = child.get("data", {})
            if data.get("parentCollection") != collection_key:
                continue
            child_path = f"{path}/{data['name']}" if path else data["name"]
            child_rel_path = f"{rel_path}/{data['name']}" if rel_path else data["name"]
            if any(
                child_rel_path == item or child_rel_path.startswith(f"{item}/")
                for item in self.exclude
            ):
                continue
            self._walk_collection(child["key"], collections, child_path, entries, child_rel_path)

    def _add_item(self, item: dict[str, Any], path: str, entries: list[ManifestEntry]) -> None:
        data = item.get("data", {})
        if data.get("itemType") in {"attachment", "note", "annotation"}:
            return

        children = self._zot.everything(self._zot.children(item["key"]))
        attachments = [
            child
            for child in children
            if self._is_pdf_attachment(child)
        ]
        notes = [
            child for child in children if child.get("data", {}).get("itemType") == "note"
        ] if self.include_notes else []
        parent_annotations = [
            child
            for child in children
            if child.get("data", {}).get("itemType") == "annotation"
        ] if self.include_annotations else []
        for index, attachment in enumerate(attachments):
            filename = self._unique_filename(
                path,
                self._filename(data.get("title", "Untitled"), index, self._ext),
            )
            self._add_file(entries, path, filename, item, attachment, notes, parent_annotations)
        if self.include_html:
            self._snapshots.extend(
                (path, item, child, notes, parent_annotations)
                for child in children
                if child not in attachments and self._is_html_attachment(child)
            )

    def _add_file(
        self,
        entries: list[ManifestEntry],
        path: str,
        filename: str,
        item: dict[str, Any],
        attachment: dict[str, Any],
        notes: list[dict[str, Any]],
        parent_annotations: list[dict[str, Any]],
        html: bool = False,
    ) -> None:
        annotations = parent_annotations
        if self.include_annotations:
            annotations = [
                *parent_annotations,
                *[
                    child
                    for child in self._zot.everything(self._zot.children(attachment["key"]))
                    if child.get("data", {}).get("itemType") == "annotation"
                ],
            ]
        file = _ZoteroFile(item, attachment, notes, annotations, html)
        self._files[(path, filename)] = file
        entries.append(
            ManifestEntry(
                filename=filename,
                path=path,
                checksum=self._checksum(file),
                size=0,
                # Files already in the Knowledge Base keep their .txt name and text.
                previous_filename=filename.removesuffix("md") + "txt" if self._ext == "md" else None,
            )
        )

    @staticmethod
    def _roots(collections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"key": item["key"], "name": item["data"]["name"]}
            for item in collections
            if not item.get("data", {}).get("parentCollection")
        ]

    def _find(
        self,
        collections: list[dict[str, Any]],
        parent_key: str | None,
        parts: list[str],
    ) -> dict[str, Any] | None:
        if not parts:
            return None
        for item in collections:
            data = item.get("data", {})
            parent = data.get("parentCollection") or None
            if parent != parent_key or data.get("name") != parts[0]:
                continue
            if len(parts) == 1:
                return {"key": item["key"], "name": data["name"]}
            return self._find(collections, item["key"], parts[1:])
        return None

    @staticmethod
    def _is_pdf_attachment(item: dict[str, Any]) -> bool:
        data = item.get("data", {})
        if data.get("itemType") != "attachment":
            return False
        content_type = data.get("contentType", "")
        title = data.get("title", "")
        path = data.get("path", "")
        return (
            content_type == "application/pdf"
            or title.lower().endswith(".pdf")
            or path.lower().endswith(".pdf")
        )

    @staticmethod
    def _is_html_attachment(item: dict[str, Any]) -> bool:
        data = item.get("data", {})
        # Linked files and URLs have no file in Zotero storage.
        if data.get("itemType") != "attachment" or data.get("linkMode") not in {
            "imported_url", "imported_file",
        }:
            return False
        return (data.get("contentType") or "").split(";")[0].strip().lower() == "text/html" or any(
            (data.get(field) or "").lower().endswith((".html", ".htm"))
            for field in ("filename", "title")
        )

    @staticmethod
    def _filename(title: str, index: int, ext: str = "txt") -> str:
        name = re.sub(r"<[^>]+>", "", title)
        name = re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "Untitled"
        suffix = f"_{index + 1}" if index else ""
        return f"{name[:180]}{suffix}.{ext}"

    def _unique_filename(self, path: str, filename: str) -> str:
        if (path, filename) not in self._files:
            return filename
        stem, _, ext = filename.rpartition(".")
        index = 2
        while (path, f"{stem}_{index}.{ext}") in self._files:
            index += 1
        return f"{stem}_{index}.{ext}"

    def _checksum(self, file: _ZoteroFile) -> str:
        if self.checksum_mode == "content":
            try:
                return hashlib.sha256(self._file_text(file).encode()).hexdigest()
            except SourceFileUnavailable:
                pass

        parts = [
            f"{item.get('key')}:{item.get('version', item.get('data', {}).get('version', 0))}"
            for item in [file.item, file.attachment, *file.notes, *file.annotations]
        ]
        raw = ":".join([self.checksum_mode, *parts])
        return hashlib.sha256(raw.encode()).hexdigest()

    def _file_text(self, file: _ZoteroFile) -> str:
        parts = [self._attachment_text(file.attachment, file.html)]
        if self.include_notes:
            notes = [
                html.unescape(
                    re.sub(r"<[^>]+>", "", note.get("data", {}).get("note", "") or "")
                ).strip()
                for note in file.notes
            ]
            notes = [note for note in notes if note]
            if notes:
                parts.append("Zotero notes\n\n" + "\n\n".join(notes))
        if self.include_annotations:
            annotations = []
            for item in file.annotations:
                data = item.get("data", {})
                annotation_parts = []
                if data.get("annotationPageLabel"):
                    annotation_parts.append(f"Page {data['annotationPageLabel']}")
                if data.get("annotationText"):
                    annotation_parts.append(
                        html.unescape(
                            re.sub(r"<[^>]+>", "", data["annotationText"] or "")
                        ).strip()
                    )
                if data.get("annotationComment"):
                    annotation_parts.append(
                        html.unescape(
                            re.sub(r"<[^>]+>", "", data["annotationComment"] or "")
                        ).strip()
                    )
                annotations.append("\n".join(part for part in annotation_parts if part))
            annotations = [annotation for annotation in annotations if annotation]
            if annotations:
                parts.append("Zotero annotations\n\n" + "\n\n".join(annotations))
        return "\n\n".join(part for part in parts if part)

    def _attachment_text(self, attachment: dict[str, Any], html: bool = False) -> str:
        attachment_key = attachment["key"]
        if attachment_key in self._text_cache:
            return self._text_cache[attachment_key]

        if html or self.docling_url:
            # Zotero's own full text is skipped: it is raw HTML for snapshots,
            # and with Docling on, every file must come from Docling.
            content = self._attachment_bytes(attachment_key, html)
            if html:
                content = _snapshot_html(content, attachment.get("data", {}).get("filename") or "")
            if self.docling_url:
                text = self._docling_text(f"{attachment_key}.{'html' if html else 'pdf'}", content)
            else:
                charset = re.search(rb"charset=[\"']?([\w-]+)", content[:2048])
                try:
                    page = content.decode(charset.group(1).decode() if charset else "utf-8", "replace")
                except LookupError:
                    page = content.decode("utf-8", "replace")
                text = _html_to_text(page)
            if not text.strip():
                raise SourceFileUnreadable(f"No text found in attachment {attachment_key}")
            self._text_cache[attachment_key] = text
            return text

        try:
            text = self._zot.fulltext_item(attachment_key).get("content", "")
            if text:
                self._text_cache[attachment_key] = text
                return text
        except Exception:
            pass

        return self._extract_pdf_text(attachment_key, self._attachment_bytes(attachment_key))

    def _attachment_bytes(self, attachment_key: str, html: bool = False) -> bytes:
        try:
            return self._zot.file(attachment_key)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) != 404 and "404" not in str(exc):
                raise
            if not self.webdav_url:
                raise SourceFileUnavailable(
                    f"Zotero has no downloadable file for attachment {attachment_key}"
                ) from exc
            return self._webdav_file(attachment_key, html)

    def _docling_text(self, filename: str, content: bytes) -> str:
        """Convert one file with docling-serve. Errors never include the URL or the params."""
        data = {key: _form_value(value) for key, value in self.docling_params.items() if value is not None}
        data["to_formats"] = "md" if self.output_format == "md" else "text"
        try:
            response = httpx.post(
                f"{self.docling_url}/v1/convert/file",
                data=data,
                files={"files": (filename, content)},
                timeout=self.docling_timeout,
            )
        except httpx.HTTPError as exc:
            raise SourceFileUnavailable(f"Docling request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise SourceFileUnavailable(f"Docling returned HTTP {response.status_code}")
        try:
            result = response.json()
            document = result.get("document") or {}
        except (ValueError, AttributeError):
            raise SourceFileUnavailable("Docling returned an unexpected response") from None
        text = document.get("md_content" if self.output_format == "md" else "text_content") or ""
        if not text.strip():
            raise SourceFileUnreadable(
                f"Docling returned no text for {filename} (status: {result.get('status')})"
            )
        return text

    def _extract_pdf_text(self, attachment_key: str, pdf_bytes: bytes) -> str:
        try:
            import fitz
        except ImportError as exc:
            raise ImportError(
                "pymupdf is required for Zotero PDF extraction. "
                "Install with: pip install oikb[zotero]"
            ) from exc

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(pdf_bytes)
            tmp_path = tmp.name
        try:
            doc = fitz.open(tmp_path)
            text = "".join(page.get_text() for page in doc)
            doc.close()
            self._text_cache[attachment_key] = text
            return text
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _webdav_file(self, attachment_key: str, html: bool = False) -> bytes:
        auth = None
        if self.webdav_user or self.webdav_password:
            auth = (self.webdav_user, self.webdav_password)
        url = f"{self.webdav_url}/{attachment_key}.zip"
        response = httpx.get(url, auth=auth, timeout=120.0)
        if response.status_code == 404:
            raise SourceFileUnavailable(
                f"Zotero/WebDAV have no downloadable file for attachment {attachment_key}"
            )
        response.raise_for_status()
        if html:
            return response.content
        try:
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                for name in archive.namelist():
                    if name.lower().endswith(".pdf"):
                        return archive.read(name)
        except zipfile.BadZipFile:
            if response.content.startswith(b"%PDF"):
                return response.content
            raise
        raise SourceFileUnavailable(
            f"WebDAV archive for attachment {attachment_key} does not contain a PDF"
        )


def _form_value(value: Any) -> Any:
    """Encode a Docling option as a multipart form field; a list becomes repeated fields."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return json.dumps(value)
    if isinstance(value, list):
        return [json.dumps(item) if isinstance(item, (dict, list)) else _form_value(item) for item in value]
    return str(value)


def _snapshot_html(content: bytes, filename: str) -> bytes:
    """Return a snapshot's HTML page. Zotero stores snapshots zipped, with their assets."""
    if not content.startswith(b"PK"):
        return content
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            pages = [
                info for info in archive.infolist()
                if info.filename.lower().endswith((".html", ".htm"))
            ]
            if not pages:
                raise SourceFileUnreadable("Zotero snapshot archive contains no HTML page")
            # The attachment's own file, at any depth, else the largest page.
            page = next(
                (info for info in pages if info.filename.rsplit("/", 1)[-1] == filename),
                max(pages, key=lambda info: info.file_size),
            )
            with archive.open(page) as member:
                html_bytes = member.read(_MAX_HTML_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as exc:
        # RuntimeError: encrypted. NotImplementedError: unsupported compression.
        raise SourceFileUnreadable(f"Zotero snapshot archive cannot be read: {exc}") from exc
    if len(html_bytes) > _MAX_HTML_BYTES:
        raise SourceFileUnreadable("Zotero snapshot HTML page is larger than 50 MB")
    return html_bytes


def parse_zotero_source(source: str) -> dict[str, str | None]:
    rest = source.removeprefix("zotero:")
    library_id: str | None = None
    # Optional library ID prefix: "zotero:123456:Collection%%Sub". A numeric
    # segment before the first colon is treated as the library ID, allowing
    # multiple Zotero libraries in a single .oikb.yaml. Plain collection paths
    # (e.g. "zotero:Research%%ML") are unchanged — collection names are not
    # purely numeric, so there is no ambiguity.
    if ":" in rest:
        head, tail = rest.split(":", 1)
        if head.isdigit():
            library_id = head
            rest = tail
    return {"hierarchy": None if rest in {"", "*"} else rest, "library_id": library_id}
