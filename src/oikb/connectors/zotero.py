# ---
# co_authored_by:
#   - @thiswillbeyourgithub
#     pull_request: https://github.com/open-webui/oikb/pull/61
# ---

"""Zotero connector - sync PDF and HTML-snapshot attachments from a Zotero library.

Auth via ZOTERO_LIBRARY_ID, ZOTERO_API_KEY, and optional ZOTERO_LIBRARY_TYPE.
Source syntax: zotero:<collection>%%<subcollection>. Use bare zotero: for all
top-level collections and unfiled library items.

PDFs are extracted with pymupdf and emitted as .txt. HTML snapshots (web
pages saved via the Zotero Connector browser extension) are extracted with
trafilatura and emitted as .md with a YAML frontmatter carrying the source
URL and access date for RAG provenance. HTML support requires the [web]
extra; without it, HTML attachments are skipped and only PDFs are synced.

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
    ZOTERO_SKIP_HTML_123456               ZOTERO_SKIP_HTML
    ZOTERO_HTML_MAX_BYTES_123456          ZOTERO_HTML_MAX_BYTES
"""

from __future__ import annotations

import html
import hashlib
import io
import logging
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from typing import Any

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable

HIERARCHY_SEP = "%%"
PDF_CONTENT_TYPE = "application/pdf"
HTML_CONTENT_TYPE = "text/html"
# linkMode values that actually have retrievable bytes on Zotero storage.
# linked_url / linked_file reference external resources the daemon can't fetch;
# embedded_image_attachment is Zotero's internal note-image type, not web content.
_HTML_LINK_MODES = {"imported_url", "imported_file"}
_DEFAULT_HTML_MAX_BYTES = 25 * 1024 * 1024

_log = logging.getLogger(__name__)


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
    content_type: str
    # Zotero's stored filename for the attachment (e.g. "index.html"); used to
    # pick the primary HTML out of a multi-file snapshot zip.
    data_filename: str


class ZoteroConnector(BaseConnector):
    """Sync PDF (.txt) and HTML snapshot (.md) attachments from Zotero collections."""

    def __init__(
        self,
        hierarchy: str | None = None,
        library_id: str | None = None,
        library_type: str | None = None,
        api_key: str | None = None,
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
        self.webdav_url = _zotero_env("ZOTERO_WEBDAV_URL", library_id).rstrip("/")
        self.webdav_user = _zotero_env("ZOTERO_WEBDAV_USER", library_id)
        self.webdav_password = _zotero_env("ZOTERO_WEBDAV_PASSWORD", library_id)
        self.skip_html = _zotero_env("ZOTERO_SKIP_HTML", library_id).strip().lower() in {
            "1", "true", "yes", "on",
        }
        try:
            self.html_max_bytes = int(
                _zotero_env("ZOTERO_HTML_MAX_BYTES", library_id, str(_DEFAULT_HTML_MAX_BYTES))
            )
        except ValueError:
            raise ValueError("ZOTERO_HTML_MAX_BYTES must be an integer.")
        self._html_available = _html_available()
        if not self.skip_html and not self._html_available:
            _log.warning(
                "oikb[web] not installed: Zotero HTML snapshot attachments will be "
                "skipped. Install `oikb[zotero,web]` to ingest them as markdown."
            )
        self._files: dict[tuple[str, str], _ZoteroFile] = {}
        self._text_cache: dict[str, str] = {}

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
            if self._is_supported_attachment(child)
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
            content_type = self._attachment_content_type(attachment)
            filename = self._unique_filename(
                path,
                self._filename(data.get("title", "Untitled"), index, content_type),
            )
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
            file = _ZoteroFile(
                item=item,
                attachment=attachment,
                notes=notes,
                annotations=annotations,
                content_type=content_type,
                data_filename=attachment.get("data", {}).get("filename", "") or "",
            )
            self._files[(path, filename)] = file
            entries.append(
                ManifestEntry(
                    filename=filename,
                    path=path,
                    checksum=self._checksum(file),
                    size=0,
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

    def _is_supported_attachment(self, item: dict[str, Any]) -> bool:
        data = item.get("data", {})
        if data.get("itemType") != "attachment":
            return False
        content_type = self._attachment_content_type(item)
        if content_type == PDF_CONTENT_TYPE:
            return True
        if content_type == HTML_CONTENT_TYPE:
            if self.skip_html or not self._html_available:
                return False
            # text/html with linked_url/linked_file has no retrievable bytes;
            # embedded_image_attachment is a note-image, not a web snapshot.
            return data.get("linkMode", "") in _HTML_LINK_MODES
        return False

    @staticmethod
    def _attachment_content_type(item: dict[str, Any]) -> str:
        data = item.get("data", {})
        # Strip MIME parameters: "text/html; charset=utf-8" → "text/html".
        declared = (data.get("contentType", "") or "").split(";", 1)[0].strip().lower()
        if declared in (PDF_CONTENT_TYPE, HTML_CONTENT_TYPE):
            return declared
        # Declared type is empty or non-standard (application/x-pdf,
        # application/octet-stream, …): fall back to filename inference so
        # bare .pdf/.html titles still route to the right pipeline. Preserves
        # pre-HTML behavior of _is_pdf_attachment, which accepted .pdf titles
        # regardless of contentType.
        for candidate in (data.get("title", ""), data.get("path", "")):
            name = (candidate or "").lower()
            if name.endswith(".pdf"):
                return PDF_CONTENT_TYPE
            if name.endswith(".html") or name.endswith(".htm"):
                return HTML_CONTENT_TYPE
        return declared

    @staticmethod
    def _filename(title: str, index: int, content_type: str) -> str:
        name = re.sub(r"<[^>]+>", "", title)
        name = re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "Untitled"
        suffix = f"_{index + 1}" if index else ""
        # .md for HTML snapshots lets Open WebUI's markdown chunker preserve
        # heading/list structure; PDFs keep .txt for pymupdf's plain output.
        ext = "md" if content_type == HTML_CONTENT_TYPE else "txt"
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
        parts = [self._attachment_text(file)]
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

    def _attachment_text(self, file: _ZoteroFile) -> str:
        attachment_key = file.attachment["key"]
        if attachment_key in self._text_cache:
            return self._text_cache[attachment_key]

        if file.content_type == PDF_CONTENT_TYPE:
            # fulltext_item short-circuit is safe for PDFs — Zotero returns
            # extracted text. For HTML snapshots it returns the raw HTML
            # source (base64 data URIs and all), which is useless as RAG
            # context, so the HTML path skips it and parses the file itself.
            try:
                text = self._zot.fulltext_item(attachment_key).get("content", "")
                if text:
                    self._text_cache[attachment_key] = text
                    return text
            except Exception:
                pass

        raw_bytes = self._download_file(file)

        if file.content_type == HTML_CONTENT_TYPE:
            html_bytes = _unwrap_html_bytes(
                raw_bytes, file.data_filename, self.html_max_bytes
            )
            text = _html_to_md(html_bytes, file.item)
            self._text_cache[attachment_key] = text
            return text

        return self._extract_pdf_text(attachment_key, raw_bytes)

    def _download_file(self, file: _ZoteroFile) -> bytes:
        attachment_key = file.attachment["key"]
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
            return self._webdav_file(attachment_key, file.content_type)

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

    def _webdav_file(self, attachment_key: str, content_type: str) -> bytes:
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
        # For HTML we unwrap the zip downstream (same code path as the Zotero
        # cloud response, which is also a zip), so hand back the raw payload.
        if content_type == HTML_CONTENT_TYPE:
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


def _html_available() -> bool:
    try:
        import trafilatura  # noqa: F401
    except ImportError:
        return False
    return True


def _unwrap_html_bytes(raw: bytes, data_filename: str, max_bytes: int) -> bytes:
    """Return the primary HTML payload from a Zotero attachment download.

    Zotero Storage transparently compresses text/HTML on upload, so even
    logically-single-file snapshots arrive as zips. Pre-SingleFile snapshots
    (pre-Zotero 5.0.93) are also zips containing index.html plus assets.
    Magic-byte check disambiguates; otherwise the bytes are raw HTML.

    ``max_bytes`` caps the unwrapped payload. The cap is enforced *before*
    decompression via the zip central-directory size, then again on read to
    defend against a lying zip header (decompression-bomb protection).
    """
    if not raw.startswith(b"PK\x03\x04"):
        if len(raw) > max_bytes:
            raise SourceFileUnavailable(
                f"HTML payload exceeds ZOTERO_HTML_MAX_BYTES "
                f"({len(raw)} > {max_bytes} bytes)"
            )
        return raw
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            html_names = [
                name for name in archive.namelist()
                if name.lower().endswith((".html", ".htm"))
            ]
            if not html_names:
                raise SourceFileUnavailable("Zotero snapshot zip contains no HTML file")
            # Prefer the filename Zotero recorded on the attachment, then a
            # root-level index.html, then the largest HTML member (asset
            # fragments are typically much smaller than the main document).
            wanted = (data_filename or "").lower()
            chosen = None
            for name in html_names:
                if name.lower() == wanted:
                    chosen = name
                    break
            if chosen is None:
                for name in html_names:
                    lowered = name.lower()
                    if lowered == "index.html" or lowered.endswith("/index.html"):
                        chosen = name
                        break
            if chosen is None:
                chosen = max(html_names, key=lambda n: archive.getinfo(n).file_size)
            info = archive.getinfo(chosen)
            # First line of defense: the zip header's declared uncompressed
            # size. Honest zips lose cheaply here; lying zips get caught by
            # the read-cap below.
            if info.file_size > max_bytes:
                raise SourceFileUnavailable(
                    f"Zotero snapshot HTML member exceeds ZOTERO_HTML_MAX_BYTES "
                    f"({info.file_size} > {max_bytes} bytes)"
                )
            # Streaming read with a one-byte overrun: catches a zip that
            # declares a small file_size but deflates to something larger.
            with archive.open(chosen) as member:
                data = member.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise SourceFileUnavailable(
                    f"Zotero snapshot HTML member exceeds ZOTERO_HTML_MAX_BYTES "
                    f"(> {max_bytes} bytes)"
                )
            return data
    except zipfile.BadZipFile as exc:
        raise SourceFileUnavailable(f"Zotero snapshot zip is corrupt: {exc}") from exc


def _html_to_md(html_bytes: bytes, parent_item: dict[str, Any]) -> str:
    """Convert HTML snapshot bytes to markdown with a YAML provenance header.

    Uses trafilatura to strip page chrome (nav/footer/comments/related rails)
    and emit clean markdown. The frontmatter block carries the source URL and
    access date so RAG retrieval surfaces citation metadata in the first chunk.
    """
    import trafilatura

    body = trafilatura.extract(
        html_bytes,
        output_format="markdown",
        include_links=True,
        include_tables=True,
    ) or ""
    frontmatter = _frontmatter(parent_item)
    if frontmatter and body:
        return f"{frontmatter}\n\n{body}"
    return frontmatter or body


def _frontmatter(parent_item: dict[str, Any]) -> str:
    data = parent_item.get("data", {}) or {}
    fields = {
        "title": data.get("title", "") or "",
        "url": data.get("url", "") or "",
        "website": data.get("websiteTitle", "") or "",
        "accessed": data.get("accessDate", "") or "",
        "zotero_key": parent_item.get("key", "") or "",
    }
    present = {k: v for k, v in fields.items() if v}
    if not present:
        return ""
    lines = ["---"]
    for key, value in present.items():
        # Order matters: escape backslashes first, then quotes, then line
        # terminators. YAML 1.2 double-quoted scalars honor \n and \r as C
        # escapes, so an un-escaped newline would break the single-line entry.
        escaped = (
            str(value)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        lines.append(f'{key}: "{escaped}"')
    lines.append("---")
    return "\n".join(lines)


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
