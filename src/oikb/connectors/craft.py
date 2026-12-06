"""Craft connector — sync documents from a Craft space.

Auth via CRAFT_API_URL, CRAFT_API_KEY env vars (or an `auth:` block with
api_url / api_key). Create an API connection in Craft with "All Documents"
scope and read-only permission; the API URL looks like
https://connect.craft.do/links/<link>/api/v1. The key is optional for a
connection in Public access mode.

The API URL identifies the space, so it never appears in an error message:
errors name only the endpoint, such as /documents?folderId=….
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import re
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable

LOCATIONS = ("unsorted", "daily_notes", "templates")
_BUILTIN_FOLDERS = {"unsorted", "daily_notes", "trash", "templates"}
DAILY_NOTES_PATH = "Daily Notes"

# Craft allows 100 requests a minute per space (and 50 per 10 seconds per IP).
# Requests are spaced MIN_INTERVAL apart to stay under that, and a 429 is
# retried MAX_RETRIES times; without a Retry-After the fallback waits add up
# to just over a minute, long enough for the window to reset.
MIN_INTERVAL = 0.6
MAX_RETRIES = 5
MAX_RETRY_DELAY = 60.0
SERVER_RETRIES = 2

_SAFE_PARAMS = ("folderId", "location")
_PAGINATION_KEYS = ("nextCursor", "cursor", "next", "hasMore")

_PAGE_TITLE = re.compile(r"^(\s*)<pageTitle>(.*)</pageTitle>\s*$")
_PAGE_OPEN = re.compile(r"^\s*<page\s+id=[^>]*>\s*$")
_WRAPPER = re.compile(r"^\s*</?content>\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


class CraftAPIError(RuntimeError):
    """A Craft API failure, worded without the secret API URL."""


def _safe_name(name: str | None) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name or "Untitled").strip() or "Untitled"


def _to_markdown(text: str) -> str:
    """Turn Craft's tagged markdown into plain markdown.

    Craft wraps each page as <page id=…><pageTitle>…</pageTitle><content>…</content></page>.
    Page titles become headings, one level deeper per nested page; the wrapper tags are dropped.
    Lines inside fenced code blocks are kept as they are.
    """
    lines: list[str] = []
    depth = 0
    fence: str | None = None
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if fence:
            lines.append(line)
            if marker and marker.group(1) == fence:
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            lines.append(line)
            continue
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


def _describe(path: str, params: dict[str, str] | None) -> str:
    """Name a request by endpoint and its non-secret query params."""
    safe = {k: v for k, v in (params or {}).items() if k in _SAFE_PARAMS}
    return f"{path}?{urlencode(safe)}" if safe else path


def _header_delay(resp: httpx.Response) -> float | None:
    """Seconds to wait according to Retry-After or X-RateLimit-Reset, if either is usable."""
    retry_after = resp.headers.get("Retry-After", "").strip()
    if retry_after:
        try:
            return float(retry_after)
        except ValueError:
            pass
        try:
            when = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError):
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return (when - datetime.now(timezone.utc)).total_seconds()
    try:
        reset = float(resp.headers.get("X-RateLimit-Reset", ""))
    except ValueError:
        return None
    # Craft sends the seconds left in the window; a large value would be a Unix time.
    return reset - time.time() if reset > 1e9 else reset


def _retry_delay(resp: httpx.Response, attempt: int) -> float:
    delay = _header_delay(resp)
    if delay is None or not math.isfinite(delay):
        delay = min(2 ** (attempt + 1), 30) + random.uniform(0, 1)
    return min(max(delay, 0.0), MAX_RETRY_DELAY)


def _items(resp: httpx.Response, where: str) -> list[dict[str, Any]]:
    """Return a list response's items, refusing anything that could hide documents.

    A missing document looks deleted to the sync, which would remove it from the
    knowledge base, so an unexpected shape or a paginated response is an error.
    """
    try:
        data = resp.json()
    except ValueError:
        raise CraftAPIError(f"Craft returned a non-JSON response from {where}") from None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise CraftAPIError(f"Unexpected Craft response from {where}: expected an object with an items list")
    items = data["items"]
    total = data.get("total")
    if any(data.get(k) for k in _PAGINATION_KEYS) or (isinstance(total, int) and total > len(items)):
        raise CraftAPIError(
            f"Craft returned a paginated response from {where}; oikb does not support Craft pagination yet. "
            "Please report this."
        )
    if not all(isinstance(item, dict) for item in items):
        raise CraftAPIError(f"Unexpected Craft response from {where}: items must be objects")
    return items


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
        # read_file runs on several threads; the throttle is shared.
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def _throttle(self) -> None:
        with self._lock:
            wait = self._next_slot - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_slot = time.monotonic() + MIN_INTERVAL

    def _get(
        self, path: str, params: dict[str, str] | None = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        """GET with client-side pacing and retries on 429; errors never include the API URL."""
        where = _describe(path, params)
        waited = 0.0
        for attempt in range(MAX_RETRIES + 1):
            self._throttle()
            try:
                resp = self._http.get(path, params=params, headers=headers)
            except httpx.RequestError as e:
                detail = str(e).replace(self._api_url, "<CRAFT_API_URL>")
                raise CraftAPIError(f"Craft API request to {where} failed: {type(e).__name__}: {detail}") from None
            # sync.py only retries an httpx.HTTPStatusError, so server errors are retried here.
            server_error = resp.status_code >= 500 and attempt < SERVER_RETRIES
            if not (resp.status_code == 429 or server_error) or attempt == MAX_RETRIES:
                break
            delay = float(2**attempt) if server_error else _retry_delay(resp, attempt)
            waited += delay
            time.sleep(delay)
        if resp.status_code == 429:
            raise CraftAPIError(
                f"Craft rate limit still exceeded on {where} after {MAX_RETRIES} retries over {waited:.0f}s. "
                "The limit of 100 requests a minute is shared with other API and MCP clients of this space."
            )
        if resp.is_error:
            hint = " Check CRAFT_API_KEY and the connection's access mode." if resp.status_code in (401, 403) else ""
            raise CraftAPIError(f"Craft API {resp.status_code} {resp.reason_phrase} on {where}.{hint}")
        return resp

    def _list(self, path: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        return _items(self._get(path, params=params), _describe(path, params))

    def _documents(self, **params: str) -> list[dict[str, Any]]:
        return self._list("/documents", {"fetchMetadata": "true", **params})

    def _queries(self) -> list[tuple[dict[str, str], str]]:
        """Return (params, path) pairs to list, parents before children.

        A folderId query lists only that folder's own documents, and documentCount
        counts only those, so a folder with none is skipped while its subfolders are
        still listed. Location and folder queries never return trashed documents.
        """
        if self._location:
            return [({"location": self._location}, "")]

        tree = self._list("/folders")

        def walk(folders: list[dict[str, Any]], prefix: str) -> list[tuple[dict[str, Any], str]]:
            out: list[tuple[dict[str, Any], str]] = []
            for f in folders:
                if not f.get("id"):
                    raise CraftAPIError(f"Craft returned a folder without an id under {prefix or 'the root'}")
                path = f"{prefix}/{_safe_name(f.get('name'))}" if prefix else _safe_name(f.get("name"))
                out.append((f, path))
                out.extend(walk(f.get("folders") or [], path))
            return out

        custom = [f for f in tree if f.get("id") not in _BUILTIN_FOLDERS]
        if self._folder:
            matches = [(f, p) for f, p in walk(custom, "") if self._folder in (f.get("id"), f.get("name"))]
            if not matches:
                raise ValueError(f"Craft folder not found: {self._folder}")
            if len(matches) > 1:
                raise ValueError(f"Craft folder name is ambiguous, use its id: {self._folder}")
            root = matches[0][0]
            scope = [(root, ""), *walk(root.get("folders") or [], "")]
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
        # A document listed twice keeps the last (deepest) path.
        docs: dict[str, tuple[dict[str, Any], str]] = {}
        for params, path in self._queries():
            for doc in self._documents(**params):
                if not doc.get("id"):
                    where = path or _describe("/documents", params)
                    raise CraftAPIError(f"Craft returned a document without an id in {where}")
                docs[doc["id"]] = (doc, path)

        entries: list[ManifestEntry] = []
        for doc_id, (doc, path) in docs.items():
            title = doc.get("title") or "Untitled"
            modified = doc.get("lastModifiedAt") or doc.get("createdAt") or ""
            # Without any timestamp, a title change is the only edit oikb can see.
            version = modified or f"title:{title}"
            entry = ManifestEntry(
                filename=f"{_safe_name(title)[:50]}_{doc_id[:8]}.md",
                path=path,
                checksum=hashlib.sha256(f"{doc_id}:{version}".encode()).hexdigest()[:16],
                size=0,
                source_url=doc.get("clickableLink"),
                last_edited=modified or None,
            )
            if entry.display_path in self._cache:
                raise ValueError(f"Two Craft documents map to the same file: {entry.display_path}")
            entries.append(entry)
            # /blocks takes the document's root block id, which matches its id today.
            self._cache[entry.display_path] = (doc.get("rootBlockId") or doc_id, title)
        entries.sort(key=lambda e: e.display_path)
        return entries

    def read_file(self, path: str, filename: str) -> bytes:
        key = f"{path}/{filename}" if path else filename
        cached = self._cache.get(key)
        if not cached:
            raise FileNotFoundError(f"Document not found: {key}")
        block_id, title = cached
        resp = self._get("/blocks", params={"id": block_id}, headers={"Accept": "text/markdown"})
        text = _to_markdown(resp.text)
        if not text:
            raise SourceFileUnavailable(f"Craft returned no content for document {block_id}")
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
    for name in ("folder", "location"):
        if name in params and not params[name].strip():
            raise ValueError(f"Invalid Craft source. {name} needs a value")
    folder = params.get("folder") or None
    location = params.get("location") or None
    if location and location not in LOCATIONS:
        raise ValueError("Invalid Craft source. Expected location=unsorted, daily_notes or templates")
    return {"folder": folder, "location": location}
