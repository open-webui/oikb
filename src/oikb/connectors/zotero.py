# ---
# co_authored_by:
#   - @thiswillbeyourgithub
#     pull_request: https://github.com/open-webui/oikb/pull/61
# ---

"""Zotero connector - sync PDF attachment text from a Zotero library.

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
    OIKB_DOCLING_123456                 OIKB_DOCLING
    OIKB_DOCLING_URL_123456             OIKB_DOCLING_URL
    OIKB_DOCLING_PARAMS_123456          OIKB_DOCLING_PARAMS

Docling-based PDF extraction
----------------------------
Opt-in: set OIKB_DOCLING=true plus OIKB_DOCLING_URL (and optionally
OIKB_DOCLING_PARAMS, a JSON object). When on, every PDF attachment is
sent to docling-serve and the markdown it returns replaces pymupdf's
plain text. Attachment filenames switch to .md so markdown-aware chunkers
downstream can take advantage of the preserved tables. Zotero's own
indexed full text is skipped — the file extension always tells the truth
about which path produced the content. See docs/docling.md for the
operational trade-offs. The old Open WebUI names (DOCLING_SERVER_URL,
DOCLING_PARAMS) are deliberately not read, so a shared env file never
flips the switch by accident.
"""

from __future__ import annotations

import html
import hashlib
import io
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from typing import Any

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable
from oikb.connectors import _docling

HIERARCHY_SEP = "%%"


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


class ZoteroConnector(BaseConnector):
    """Sync PDF attachments in Zotero collections as extracted text.

    Pymupdf → `.txt` by default. Set OIKB_DOCLING=true to route PDFs
    through a running docling-serve → `.md` with tables preserved and
    (if `picture_description_custom_config` is set in
    OIKB_DOCLING_PARAMS) vision-model descriptions for figures.
    """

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
        self._files: dict[tuple[str, str], _ZoteroFile] = {}
        self._text_cache: dict[str, str] = {}
        self._pdf_cache: dict[str, bytes] = {}
        # Docling: validated at __init__ (connector build time) so a bad
        # setting fails here, not on the first attachment. In `oikb daemon`
        # mode the connector is built lazily for the first scheduled sync,
        # so the error lands in the sync-error log rather than aborting
        # the process at boot; in `oikb sync` one-shot mode it aborts the
        # command. load_settings returns None when OIKB_DOCLING is
        # unset/false — the normal, pymupdf path.
        self._docling = _docling.load_settings(
            lambda key: _zotero_env(key, library_id)
        )
        if self._docling is not None:
            _docling.probe(self._docling)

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
                self._filename(
                    data.get("title", "Untitled"),
                    index,
                    use_docling=self._docling is not None,
                ),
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
            file = _ZoteroFile(item, attachment, notes, annotations)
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
    def _filename(title: str, index: int, use_docling: bool = False) -> str:
        name = re.sub(r"<[^>]+>", "", title)
        name = re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "Untitled"
        suffix = f"_{index + 1}" if index else ""
        # .md iff docling actually produced the bytes — downstream chunkers
        # can rely on the extension matching the content.
        ext = "md" if use_docling else "txt"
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
                if self._docling is not None:
                    # Hash the PDF bytes + the params fingerprint, not the
                    # markdown docling produces. Transient docling failures
                    # give no bytes, but _checksum isn't called in that case
                    # (the prior KB entry is reused on SourceFileUnavailable
                    # below). Tweaks to vision model / OCR params re-ingest
                    # once, then stay stable.
                    pdf_bytes = self._pdf_bytes(file.attachment["key"])
                    return _docling.item_checksum(self._docling, pdf_bytes)
                return hashlib.sha256(self._file_text(file).encode()).hexdigest()
            except SourceFileUnavailable:
                pass

        parts = [
            f"{item.get('key')}:{item.get('version', item.get('data', {}).get('version', 0))}"
            for item in [file.item, file.attachment, *file.notes, *file.annotations]
        ]
        bits = [self.checksum_mode, *parts]
        if self._docling is not None:
            # Also fold the fingerprint into version mode, so a params change
            # (e.g. toggling picture_description_custom_config on) triggers a
            # re-ingest even though no Zotero version shifted.
            bits.append(f"docling:{self._docling.params_fingerprint}")
        raw = ":".join(bits)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _file_text(self, file: _ZoteroFile) -> str:
        parts = [self._attachment_text(file.attachment["key"])]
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

    def _attachment_text(self, attachment_key: str) -> str:
        if attachment_key in self._text_cache:
            return self._text_cache[attachment_key]

        if self._docling is not None:
            # Docling-on: every PDF goes through docling, Zotero's own
            # indexed text is deliberately not consulted so the .md
            # extension stays honest (`.md` on disk ⇔ docling produced it).
            pdf_bytes = self._pdf_bytes(attachment_key)
            md = _docling.extract(
                self._docling, f"{attachment_key}.pdf", pdf_bytes
            )
            self._text_cache[attachment_key] = md
            return md

        try:
            text = self._zot.fulltext_item(attachment_key).get("content", "")
            if text:
                self._text_cache[attachment_key] = text
                return text
        except Exception:
            pass

        pdf_bytes = self._pdf_bytes(attachment_key)
        return self._extract_pdf_text(attachment_key, pdf_bytes)

    def _pdf_bytes(self, attachment_key: str) -> bytes:
        if attachment_key in self._pdf_cache:
            return self._pdf_cache[attachment_key]
        try:
            pdf_bytes = self._zot.file(attachment_key)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) != 404 and "404" not in str(exc):
                raise
            if not self.webdav_url:
                raise SourceFileUnavailable(
                    f"Zotero has no downloadable file for attachment {attachment_key}"
                ) from exc
            pdf_bytes = self._webdav_file(attachment_key)
        self._pdf_cache[attachment_key] = pdf_bytes
        return pdf_bytes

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

    def _webdav_file(self, attachment_key: str) -> bytes:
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
