"""Craft connector — sync documents from a Craft space.

Auth via CRAFT_API_URL and optional CRAFT_API_KEY env vars (or an auth block
with base_url and token).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable

LOCATIONS = ("unsorted", "daily_notes", "templates")
_BUILTIN_FOLDERS = frozenset({"unsorted", "daily_notes", "trash", "templates"})
_MAX_RETRIES = 5

_PAGE_OPEN = re.compile(r"^\s*<page\s+[^>]+>\s*$")
_PAGE_TITLE = re.compile(r"^\s*<pageTitle>(.*)</pageTitle>\s*$")
_WRAPPER = re.compile(r"^\s*(?:</?content>|<content>\s*</content>)\s*$")
_INLINE_CONTENT = re.compile(r"^\s*<content>(.*)</content>\s*$")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^#[ \t]+\S")


def _safe_name(name: str | None) -> str:
    safe = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", name or "Untitled").strip()
    return "Untitled" if safe in {"", ".", ".."} else safe


def _to_markdown(text: str) -> str:
    """Convert Craft's tagged page markdown into plain markdown."""
    lines: list[str] = []
    depth = 0
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if fence_char:
            lines.append(line)
            leading = len(line) - len(line.lstrip(" "))
            trimmed = line[leading:].rstrip(" \t")
            if leading <= 3 and len(trimmed) >= fence_len and set(trimmed) == {fence_char}:
                fence_char = ""
                fence_len = 0
            continue
        fence_match = _FENCE_OPEN.match(line)
        if fence_match:
            marker, rest = fence_match.groups()
            if marker[0] == "~" or "`" not in rest:
                fence_char = marker[0]
                fence_len = len(marker)
                lines.append(line)
                continue
        if _PAGE_OPEN.match(line):
            depth += 1
            continue
        if depth > 0:
            if line.strip() == "</page>":
                depth -= 1
                continue
            title_match = _PAGE_TITLE.match(line)
            if title_match:
                heading = title_match.group(1).strip()
                if heading:
                    lines.append(f"{'#' * min(depth, 6)} {heading}")
                    lines.append("")
                continue
            if _WRAPPER.match(line):
                continue
            inline_content = _INLINE_CONTENT.match(line)
            if inline_content:
                lines.append(inline_content.group(1))
                continue
        lines.append(line)
    return "\n".join(lines).strip()


class CraftConnector(BaseConnector):
    """Sync documents from a Craft space through an API connection."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        folder: str | None = None,
        location: str | None = None,
    ) -> None:
        raw_url = (base_url if base_url is not None else os.environ.get("CRAFT_API_URL", "")).strip()
        if not raw_url:
            raise ValueError("Craft API URL required. Set CRAFT_API_URL (and CRAFT_API_KEY for API Key connections).")
        if "://" not in raw_url:
            raw_url = f"https://{raw_url}"
        raw_url = raw_url.rstrip("/")
        url_error = "Invalid Craft API URL. Expected a full URL such as https://connect.craft.do/..."
        try:
            parsed_url = urlsplit(raw_url)
            port = parsed_url.port
            http_host = httpx.URL(raw_url).host
        except (ValueError, httpx.InvalidURL):
            raise ValueError(url_error) from None
        if (
            parsed_url.scheme not in {"http", "https"}
            or not parsed_url.hostname
            or not http_host
            or port == 0
            or parsed_url.netloc.endswith(":")
            or parsed_url.username is not None
            or parsed_url.password is not None
            or any(c.isspace() for c in raw_url)
            or "\\" in raw_url
            or "?" in raw_url
            or "#" in raw_url
        ):
            raise ValueError(url_error)

        if folder is not None:
            folder = folder.strip()
            if not folder:
                raise ValueError("Invalid Craft folder. folder needs a value.")
        if location is not None:
            location = location.strip()
            if not location:
                raise ValueError("Invalid Craft location. location needs a value.")
        if folder and location:
            raise ValueError("Use a Craft folder or location, not both.")
        if location and location not in LOCATIONS:
            raise ValueError("Invalid Craft location. Expected unsorted, daily_notes or templates.")

        resolved_token = (token if token is not None else os.environ.get("CRAFT_API_KEY", "")).strip()
        self._folder = folder
        self._location = location
        headers = {"Accept": "application/json"}
        if resolved_token:
            headers["Authorization"] = f"Bearer {resolved_token}"
        self._http = httpx.Client(base_url=raw_url, headers=headers, timeout=30.0, follow_redirects=False)
        self._cache: dict[str, tuple[str, str]] = {}

    def _get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """GET a Craft endpoint with 429 and 5xx retries, keeping the secret API URL out of errors."""
        shown = {key: value for key, value in (params or {}).items() if key in ("folderId", "location")}
        endpoint = f"{path}?{urlencode(shown)}" if shown else path
        rate_retries = 0
        server_retries = 0
        while True:
            try:
                resp = self._http.get(path, params=params, headers=headers)
            except httpx.RequestError as exc:
                raise RuntimeError(f"Craft API request to {endpoint} failed: {type(exc).__name__}.") from None
            if resp.status_code == 429 and rate_retries < _MAX_RETRIES:
                delay = float(min(2 ** (rate_retries + 1), 30))
                raw_retry = resp.headers.get("Retry-After", "").strip()
                if raw_retry:
                    try:
                        seconds = float(raw_retry)
                        if seconds >= 0:
                            delay = min(seconds, 60.0)
                    except ValueError:
                        pass
                rate_retries += 1
                time.sleep(delay)
                continue
            if resp.status_code >= 500 and server_retries < 2:
                time.sleep(float(2**server_retries))
                server_retries += 1
                continue
            break

        if resp.status_code == 429:
            raise RuntimeError(f"Craft rate limit exceeded on {endpoint} after {_MAX_RETRIES} retries.")
        if not resp.is_success:
            status_text = f"{resp.status_code} {resp.reason_phrase}".rstrip()
            hint = " Check your Craft API key and access mode." if resp.status_code in (401, 403) else ""
            raise RuntimeError(f"Craft API {status_text} on {endpoint}.{hint}")
        return resp

    def _queries(self) -> list[tuple[dict[str, str], str]]:
        """Return (query_params, folder_path) pairs to fetch documents from."""
        if self._location:
            return [({"location": self._location}, "")]

        tree: list[dict[str, Any]] = self._get("/folders").json()["items"]

        def walk(folders: list[dict[str, Any]], prefix: str) -> list[tuple[dict[str, Any], str]]:
            collected: list[tuple[dict[str, Any], str]] = []
            for folder in folders:
                folder_name = _safe_name(folder.get("name"))
                folder_path = f"{prefix}/{folder_name}" if prefix else folder_name
                collected.append((folder, folder_path))
                collected.extend(walk(folder.get("folders") or [], folder_path))
            return collected

        custom = [folder for folder in tree if folder.get("id") not in _BUILTIN_FOLDERS]
        walked_custom = walk(custom, "")
        if self._folder:
            id_matches = [folder for folder, _ in walked_custom if folder.get("id") == self._folder]
            matches = id_matches or [folder for folder, _ in walked_custom if folder.get("name") == self._folder]
            if not matches:
                raise ValueError(f"Craft folder not found: {self._folder}")
            if len(matches) > 1:
                raise ValueError(f"Craft folder name is ambiguous, use its id: {self._folder}")
            root = matches[0]
            scope = [(root, ""), *walk(root.get("folders") or [], "")]
            return [
                ({"folderId": folder["id"]}, folder_path)
                for folder, folder_path in scope
                if folder.get("documentCount") != 0
            ]

        queries: list[tuple[dict[str, str], str]] = []
        builtin_counts = {folder.get("id"): folder.get("documentCount") for folder in tree}
        if builtin_counts.get("unsorted") != 0:
            queries.append(({"location": "unsorted"}, ""))
        if builtin_counts.get("daily_notes") != 0:
            queries.append(({"location": "daily_notes"}, "Daily Notes"))
        queries.extend(
            ({"folderId": folder["id"]}, folder_path)
            for folder, folder_path in walked_custom
            if folder.get("documentCount") != 0
        )
        return queries

    def build_manifest(self) -> list[ManifestEntry]:
        self._cache.clear()
        docs: dict[str, tuple[dict[str, Any], str]] = {}
        for params, folder_path in self._queries():
            for doc in self._get("/documents", params={"fetchMetadata": "true", **params}).json()["items"]:
                docs[doc["id"]] = (doc, folder_path)

        entries: list[ManifestEntry] = []
        for doc_id, (doc, folder_path) in docs.items():
            title = (doc.get("title") or "").strip() or "Untitled"
            modified = doc.get("lastModifiedAt") or doc.get("createdAt") or ""
            entry = ManifestEntry(
                filename=f"{_safe_name(title)[:50]}_{_safe_name(doc_id)}.md",
                path=folder_path,
                checksum=hashlib.sha256(f"{doc_id}:{modified}".encode()).hexdigest()[:16],
                size=0,
                source_url=doc.get("clickableLink"),
                last_edited=modified or None,
            )
            self._cache[entry.display_path] = (doc_id, title)
            entries.append(entry)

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
        if not _HEADING.match(text):
            text = f"# {title}\n\n{text}"
        return text.encode("utf-8")

    def close(self) -> None:
        self._http.close()


def parse_craft_source(source: str) -> dict[str, str | None]:
    """Parse craft:, craft:?folder=<name-or-id> or craft:?location=<location>."""
    rest = source.removeprefix("craft:")
    head, _, query = rest.partition("?")
    if head:
        raise ValueError(
            "Invalid Craft source. Expected: craft:, craft:?folder=<name-or-id> or craft:?location=<location>"
        )
    params: dict[str, str] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key in params:
            raise ValueError(f"Invalid Craft source. Duplicate parameter: {key}")
        params[key] = value
    unknown = set(params) - {"folder", "location"}
    if unknown:
        raise ValueError(f"Invalid Craft source. Unknown parameter: {min(unknown)}")
    if "folder" in params and "location" in params:
        raise ValueError("Invalid Craft source. Use folder or location, not both")
    for name in ("folder", "location"):
        if name in params and not params[name].strip():
            raise ValueError(f"Invalid Craft source. {name} needs a value")
    folder = params["folder"].strip() if "folder" in params else None
    location = params["location"].strip() if "location" in params else None
    if location and location not in LOCATIONS:
        raise ValueError("Invalid Craft source. Expected location=unsorted, daily_notes or templates")
    return {"folder": folder, "location": location}
