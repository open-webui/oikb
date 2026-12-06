"""Craft connector — sync documents from a Craft space.

Auth via CRAFT_API_URL, CRAFT_API_KEY env vars (or an `auth:` block with
api_url / api_key). Create an API connection in Craft with "All Documents"
scope and read-only permission; the API URL looks like
https://connect.craft.do/links/<link>/api/v1. The key is optional for a
connection in Public access mode.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any
from urllib.parse import parse_qsl

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable

LOCATIONS = ("unsorted", "daily_notes", "templates")
_BUILTIN_FOLDERS = {"unsorted", "daily_notes", "trash", "templates"}
DAILY_NOTES_PATH = "Daily Notes"
MAX_RETRIES = 3

_PAGE_TITLE = re.compile(r"^(\s*)<pageTitle>(.*)</pageTitle>\s*$")
_PAGE_OPEN = re.compile(r"^\s*<page(?:\s[^>]*)?>\s*$")
_WRAPPER = re.compile(r"^\s*</?(?:page|content)>\s*$")


def _safe_name(name: str | None) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name or "Untitled").strip() or "Untitled"


def _to_markdown(text: str) -> str:
    """Turn Craft's tagged markdown into plain markdown.

    Craft wraps each page as <page id=…><pageTitle>…</pageTitle><content>…</content></page>.
    Page titles become headings, one level deeper per nested page; the wrapper tags are dropped.
    """
    lines: list[str] = []
    depth = 0
    for line in text.splitlines():
        if _PAGE_OPEN.match(line):
            depth += 1
            continue
        if line.strip() == "</page>":
            depth = max(depth - 1, 0)
            continue
        title = _PAGE_TITLE.match(line)
        if title:
            lines.append(f"{'#' * min(max(depth, 1), 6)} {title.group(2).strip()}")
            lines.append("")
            continue
        if _WRAPPER.match(line):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _retry_delay(resp: httpx.Response, attempt: int) -> float:
    retry_after = resp.headers.get("Retry-After", "")
    return float(retry_after) if retry_after.isdigit() else float(2**attempt)


class CraftConnector(BaseConnector):
    """Sync documents from a Craft space through an API connection."""

    def __init__(
        self,
        api_url: str | None = None,
        api_key: str | None = None,
        folder: str | None = None,
        location: str | None = None,
    ):
        self._api_url = (api_url or os.environ.get("CRAFT_API_URL", "")).rstrip("/")
        api_key = api_key or os.environ.get("CRAFT_API_KEY", "")
        if not self._api_url:
            raise ValueError("Craft API URL required. Set CRAFT_API_URL (and CRAFT_API_KEY for API Key connections).")
        if not self._api_url.startswith(("http://", "https://")):
            self._api_url = f"https://{self._api_url}"
        if folder and location:
            raise ValueError("Use a Craft folder or location, not both.")
        self._folder = folder
        self._location = location
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.Client(base_url=self._api_url, headers=headers, timeout=30.0)
        self._cache: dict[str, tuple[str, str]] = {}

    def _get(self, url: str, **kwargs: Any) -> httpx.Response:
        """GET with retries on 429; Craft allows 100 requests a minute per space."""
        resp = self._http.get(url, **kwargs)
        for attempt in range(MAX_RETRIES):
            if resp.status_code != 429:
                break
            time.sleep(_retry_delay(resp, attempt))
            resp = self._http.get(url, **kwargs)
        resp.raise_for_status()
        return resp

    def _documents(self, **params: str) -> list[dict[str, Any]]:
        resp = self._get("/documents", params={"fetchMetadata": "true", **params})
        return resp.json().get("items", [])

    def _queries(self) -> list[tuple[dict[str, str], str]]:
        """Return (params, path) pairs to list, parents before children.

        A folderId query includes subfolders, so a document listed again under a
        subfolder takes the deeper path. Empty folders are skipped to save requests.
        """
        if self._location:
            return [({"location": self._location}, "")]

        resp = self._get("/folders")
        tree = resp.json().get("items", [])

        def walk(folders: list[dict[str, Any]], prefix: str) -> list[tuple[dict[str, Any], str]]:
            out: list[tuple[dict[str, Any], str]] = []
            for f in folders:
                path = f"{prefix}/{_safe_name(f.get('name'))}" if prefix else _safe_name(f.get("name"))
                out.append((f, path))
                out.extend(walk(f.get("folders", []), path))
            return out

        custom = [f for f in tree if f.get("id") not in _BUILTIN_FOLDERS]
        if self._folder:
            matches = [(f, p) for f, p in walk(custom, "") if self._folder in (f.get("id"), f.get("name"))]
            if not matches:
                raise ValueError(f"Craft folder not found: {self._folder}")
            if len(matches) > 1:
                raise ValueError(f"Craft folder name is ambiguous, use its id: {self._folder}")
            root = matches[0][0]
            scope = [(root, ""), *walk(root.get("folders", []), "")]
            return [({"folderId": f["id"]}, p) for f, p in scope if f.get("documentCount", 1)]

        queries: list[tuple[dict[str, str], str]] = []
        builtin_counts = {f.get("id"): f.get("documentCount", 1) for f in tree}
        if builtin_counts.get("unsorted", 1):
            queries.append(({"location": "unsorted"}, ""))
        if builtin_counts.get("daily_notes", 1):
            queries.append(({"location": "daily_notes"}, DAILY_NOTES_PATH))
        queries.extend(({"folderId": f["id"]}, p) for f, p in walk(custom, "") if f.get("documentCount", 1))
        return queries

    def build_manifest(self) -> list[ManifestEntry]:
        self._cache.clear()
        docs: dict[str, tuple[dict[str, Any], str]] = {}
        for params, path in self._queries():
            for doc in self._documents(**params):
                docs[doc["id"]] = (doc, path)

        entries: list[ManifestEntry] = []
        for doc_id, (doc, path) in docs.items():
            title = doc.get("title") or "Untitled"
            modified = doc.get("lastModifiedAt", "")
            entry = ManifestEntry(
                filename=f"{_safe_name(title)[:50]}_{doc_id[:8]}.md",
                path=path,
                checksum=hashlib.sha256(f"{doc_id}:{modified}".encode()).hexdigest()[:16],
                size=0,
                source_url=doc.get("clickableLink"),
                last_edited=modified or None,
            )
            entries.append(entry)
            self._cache[entry.display_path] = (doc_id, title)
        entries.sort(key=lambda e: e.display_path)
        return entries

    def read_file(self, path: str, filename: str) -> bytes:
        key = f"{path}/{filename}" if path else filename
        cached = self._cache.get(key)
        if not cached:
            raise FileNotFoundError(f"Document not found: {key}")
        doc_id, title = cached
        resp = self._get("/blocks", params={"id": doc_id}, headers={"Accept": "text/markdown"})
        text = _to_markdown(resp.text)
        if not text:
            raise SourceFileUnavailable(f"Craft returned no content for document {doc_id}")
        if not text.startswith("#"):
            text = f"# {title}\n\n{text}"
        return text.encode("utf-8")

    def close(self) -> None:
        self._http.close()


def parse_craft_source(source: str) -> dict[str, Any]:
    """Parse a craft: source string.

    Examples:
        craft:
        craft:?folder=Recipes
        craft:?location=daily_notes
    """
    rest = source.removeprefix("craft:")
    head, _, query = rest.partition("?")
    if head:
        raise ValueError("Invalid Craft source. Expected: craft:, craft:?folder=<name-or-id> or craft:?location=<location>")
    params = dict(parse_qsl(query, keep_blank_values=True))
    unknown = set(params) - {"folder", "location"}
    if unknown:
        raise ValueError(f"Invalid Craft source. Unknown parameter: {min(unknown)}")
    if "folder" in params and "location" in params:
        raise ValueError("Invalid Craft source. Use folder or location, not both")
    folder = params.get("folder") or None
    location = params.get("location") or None
    if location and location not in LOCATIONS:
        raise ValueError("Invalid Craft source. Expected location=unsorted, daily_notes or templates")
    return {"folder": folder, "location": location}
