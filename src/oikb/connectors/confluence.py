"""Confluence connector — sync a Confluence space to a Knowledge Base.

Supports Cloud REST API v2 (default) and Server/Data Center REST API v1.
Set CONFLUENCE_API_VERSION=v1 for Server/Data Center. Authentication uses
Basic auth with CONFLUENCE_USER, or Bearer auth when only a token is supplied.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
from collections import Counter
from dataclasses import replace
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable

# A link's visible label is the title of another page in the space, which syncs
# as its own file. Dropped with the link so a section index does not become a
# document that is nothing but titles already in the KB.
_LINK_BODY = re.compile(
    r"<ac:plain-text-link-body>.*?</ac:plain-text-link-body>", re.S | re.I
)
_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
# Where one block ends the next begins on its own line: a code block run
# together with the sentence before it reads as one thought.
_BREAK = re.compile(
    r"<br\s*/?>"
    r"|</(?:p|div|h[1-6]|li|ul|ol|tr|td|th|blockquote|pre|table|section)\s*>"
    r"|</ac:[\w.-]+\s*>",
    re.I,
)
_TAG = re.compile(r"<[^>]+>")
# Marks where a parked macro body goes back. Storage format cannot contain NUL.
_PARKED = re.compile("\x00(\\d+)\x00")
_INLINE_SPACE = re.compile(r"[^\S\n]+")


def _storage_to_text(storage_html: str) -> str:
    """Convert Confluence storage format (XHTML) to plain text."""
    if not storage_html:
        return ""

    text = _LINK_BODY.sub(" ", storage_html)

    # Macro bodies are literal text, so they are parked before the markup passes
    # run: `<[^>]+>` would otherwise treat `<![CDATA[...]]>` as one tag and
    # delete a code block or panel whole, and their entities are not escaped.
    parked: list[str] = []

    def _park(match: re.Match) -> str:
        parked.append(match.group(1))
        return f"\n\x00{len(parked) - 1}\x00\n"

    text = _CDATA.sub(_park, text)
    text = _BREAK.sub("\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)

    lines = (_INLINE_SPACE.sub(" ", line).strip() for line in text.split("\n"))
    text = "\n".join(line for line in lines if line)

    # Restored after the whitespace pass so a code block keeps its own line
    # breaks and indentation.
    return _PARKED.sub(lambda m: parked[int(m.group(1))].strip(), text).strip()


_HEADINGS = {f"h{n}": n for n in range(1, 7)}
_MARKS = {"strong": "**", "b": "**", "em": "*", "i": "*", "code": "`", "s": "~~", "del": "~~"}
# Macro settings, task bookkeeping and styling are not page text.
_SKIP = {"script", "style", "ac:parameter", "ac:task-id", "ac:task-status", "ac:placeholder"}
_LISTS = {"ul", "ol", "ac:task-list"}
_ITEMS = {"li", "ac:task"}
_BLOCKS = {"p", "div", "section", "ac:structured-macro", "ac:rich-text-body", "ac:layout-cell"}
_SPACE = re.compile(r"\s+")


def _storage_to_markdown(storage_html: str) -> str:
    """Convert Confluence storage format (XHTML) to Markdown.

    Keeps headings, lists, tables, emphasis, links and code blocks, so the
    Knowledge Base can split a page by its sections and keep table rows whole.
    """
    if not storage_html:
        return ""
    parked: list[str] = []

    def _park(match: re.Match) -> str:
        parked.append(match.group(1))
        return f"\x00{len(parked) - 1}\x00"

    text = _CDATA.sub(_park, _LINK_BODY.sub(" ", storage_html))
    writer = _MarkdownWriter(parked)
    writer.feed(text)
    return writer.result()


class _MarkdownWriter(HTMLParser):
    def __init__(self, parked: list[str]):
        super().__init__(convert_charrefs=True)
        self._parked = parked
        self._blocks: list[str] = []
        self._buf: list[str] = []
        self._saved: list[list[str]] = []
        self._marks: list[tuple[str, list[str], int, str | None]] = []
        self._skip = 0
        self._heading = 0
        self._quote = 0
        self._lists: list[list] = []
        self._list_lines: list[str] = []
        self._bullet: str | None = None
        self._tables: list[list[list[tuple[str, int, int]]]] = []
        self._cell: tuple[int, int] | None = None
        self._param: str | None = None
        self._language = ""
        self._pre = False

    # Text -----------------------------------------------------------------

    def handle_data(self, data: str) -> None:
        if self._param == "language":
            self._language = data.strip()
        if self._skip:
            return
        for i, part in enumerate(_PARKED.split(data)):
            if i % 2:
                self._code(self._parked[int(part)])
            elif part:
                self._buf.append(part)

    def _code(self, code: str) -> None:
        code = code.strip("\n")
        if not code.strip():
            return
        if self._in_cell():
            self._buf.append(f" {_SPACE.sub(' ', code).strip()} ")
            return
        self._flush()
        fence = "````" if "```" in code else "```"
        self._emit(f"{fence}{self._language}\n{code}\n{fence}")
        self._language = ""

    def _take(self) -> str:
        text = "".join(self._buf)
        self._buf = []
        lines = (_INLINE_SPACE.sub(" ", line).strip() for line in text.split("\n"))
        return "\n".join(line for line in lines if line)

    def _flush(self) -> None:
        text = self._take()
        if not text:
            return
        if self._lists:
            indent = "  " * (len(self._lists) - 1)
            prefix = self._bullet or indent + "  "
            self._bullet = None
            self._list_lines.extend(
                (prefix if i == 0 else indent + "  ") + line
                for i, line in enumerate(text.split("\n"))
            )
        elif self._heading:
            self._emit("#" * self._heading + " " + text.replace("\n", " "))
        else:
            self._emit(text)

    def _emit(self, block: str) -> None:
        if self._quote:
            block = "\n".join(f"> {line}" if line else ">" for line in block.split("\n"))
        self._blocks.append(block)

    def _in_cell(self) -> bool:
        return self._cell is not None or len(self._tables) > 1

    def _break(self) -> None:
        if self._in_cell():
            self._buf.append(" ")
        else:
            self._flush()

    # Tags -----------------------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "ac:parameter":
            self._param = attributes.get("ac:name")
        if tag in _SKIP:
            self._skip += 1
            return
        if tag in _MARKS and not self._heading:
            self._marks.append((tag, self._buf, len(self._buf), None))
        elif tag == "a":
            self._marks.append((tag, self._buf, len(self._buf), attributes.get("href")))
        elif tag == "br":
            self._buf.append(" " if self._in_cell() else "\n")
        elif tag in _HEADINGS:
            self._break()
            if not self._in_cell():
                self._heading = _HEADINGS[tag]
        elif tag in _BLOCKS or tag == "blockquote":
            self._break()
            if tag == "blockquote":
                self._quote += 1
        elif tag == "hr" and not self._in_cell():
            self._flush()
            self._emit("---")
        elif tag in _LISTS:
            self._break()
            if not self._in_cell():
                self._lists.append([tag, 0])
        elif tag in _ITEMS:
            self._break()
            if self._lists and not self._in_cell():
                kind = self._lists[-1]
                kind[1] += 1
                indent = "  " * (len(self._lists) - 1)
                marker = {"ol": f"{kind[1]}.", "ac:task-list": "- [ ]"}.get(kind[0], "-")
                self._bullet = f"{indent}{marker} "
        elif tag == "pre" and not self._in_cell():
            self._flush()
            self._saved.append(self._buf)
            self._buf = []
            self._pre = True
        elif tag == "table":
            if not self._in_cell():
                self._flush()
            self._tables.append([])
        elif tag == "tr" and len(self._tables) == 1:
            self._tables[0].append([])
        elif tag in {"td", "th"} and len(self._tables) == 1:
            self._saved.append(self._buf)
            self._buf = []
            self._cell = (_span(attributes.get("colspan")), _span(attributes.get("rowspan")))
        elif tag in {"td", "th"}:
            self._buf.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "hr"}:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "ac:parameter":
            self._param = None
        if tag in _SKIP:
            self._skip = max(self._skip - 1, 0)
            return
        if tag in _MARKS or tag == "a":
            self._close_mark(tag)
        elif tag in _HEADINGS:
            if self._heading:
                self._flush()
                self._heading = 0
        elif tag in _BLOCKS or tag == "blockquote":
            self._break()
            if tag == "blockquote" and self._quote:
                self._quote -= 1
        elif tag in _LISTS:
            self._break()
            if self._lists and not self._in_cell():
                self._lists.pop()
                if not self._lists:
                    self._emit("\n".join(self._list_lines))
                    self._list_lines = []
        elif tag in _ITEMS:
            self._break()
        elif tag in {"td", "th"} and self._cell is not None and len(self._tables) == 1:
            text = _SPACE.sub(" ", "".join(self._buf)).strip().replace("|", "\\|")
            self._buf = self._saved.pop()
            if not self._tables[0]:
                self._tables[0].append([])
            self._tables[0][-1].append((text, *self._cell))
            self._cell = None
        elif tag == "pre" and self._pre:
            code = "".join(self._buf)
            self._buf = self._saved.pop()
            self._pre = False
            self._code(code)
        elif tag == "table" and self._tables:
            rows = self._tables.pop()
            if not self._tables:
                table = _render_table(rows)
                if table:
                    self._emit(table)

    def _close_mark(self, tag: str) -> None:
        for i in range(len(self._marks) - 1, -1, -1):
            if self._marks[i][0] == tag:
                break
        else:
            return
        _, buf, start, href = self._marks.pop(i)
        if buf is not self._buf:
            return
        segment = "".join(buf[start:])
        core = segment.strip()
        if not core:
            return
        lead = segment[: len(segment) - len(segment.lstrip())]
        trail = segment[len(segment.rstrip()):]
        if tag == "a":
            if not href or not href.startswith(("http://", "https://")) or core == href:
                return
            core = f"[{core}]({href})"
        else:
            core = f"{_MARKS[tag]}{core}{_MARKS[tag]}"
        buf[start:] = [lead + core + trail]

    def result(self) -> str:
        self._flush()
        if self._list_lines:
            self._emit("\n".join(self._list_lines))
        return "\n\n".join(self._blocks).strip()


def _span(value: str | None) -> int:
    try:
        return max(int(value or 1), 1)
    except ValueError:
        return 1


def _render_table(rows: list[list[tuple[str, int, int]]]) -> str:
    """Render rows of (text, colspan, rowspan) cells as a Markdown table."""
    grid: list[list[str]] = []
    pending: dict[int, int] = {}
    for row in rows:
        cells: list[str] = []
        for text, colspan, rowspan in row:
            while pending.get(len(cells), 0):
                pending[len(cells)] -= 1
                cells.append("")
            for _ in range(colspan):
                if rowspan > 1:
                    pending[len(cells)] = rowspan - 1
                cells.append(text if _ == 0 else "")
        while pending.get(len(cells), 0):
            pending[len(cells)] -= 1
            cells.append("")
        if any(cells):
            grid.append(cells)
    if not grid:
        return ""
    width = max(len(cells) for cells in grid)
    grid = [cells + [""] * (width - len(cells)) for cells in grid]
    lines = ["| " + " | ".join(grid[0]) + " |", "|" + " --- |" * width]
    lines += ["| " + " | ".join(cells) + " |" for cells in grid[1:]]
    return "\n".join(lines)


class ConfluenceConnector(BaseConnector):
    """Sync pages from a Confluence space.

    Args:
        space_key: Confluence space key (e.g. "ENG").
        base_url:  Confluence instance URL (or CONFLUENCE_URL env var).
        user:      Confluence user email (or CONFLUENCE_USER env var).
        token:     Confluence API token (or CONFLUENCE_TOKEN env var).
        structure: "flat" or "hierarchical" manifest paths.
        fmt:       "txt" (plain text) or "md" (Markdown with headings and tables).
        api_version: "v1" or "v2" (or CONFLUENCE_API_VERSION, default "v2").
    """

    def __init__(
        self,
        space_key: str,
        base_url: str | None = None,
        user: str | None = None,
        token: str | None = None,
        structure: str = "flat",
        api_version: str | None = None,
        fmt: str = "txt",
    ):
        if structure not in {"flat", "hierarchical"}:
            raise ValueError("structure must be 'flat' or 'hierarchical'")
        if fmt not in {"txt", "md"}:
            raise ValueError("format must be 'txt' or 'md'")
        self.space_key = space_key
        self.structure = structure
        self.fmt = fmt
        self._ext = f".{fmt}"
        self._api_version = (api_version or os.environ.get("CONFLUENCE_API_VERSION", "v2")).lower()
        if self._api_version not in {"v1", "v2"}:
            raise ValueError("CONFLUENCE_API_VERSION must be 'v1' or 'v2'")

        self._base_url = (base_url or os.environ.get("CONFLUENCE_URL", "")).rstrip("/")
        self._user = user if user is not None else os.environ.get("CONFLUENCE_USER", "")
        self._token = token or os.environ.get("CONFLUENCE_TOKEN", "")

        if not self._base_url:
            raise ValueError(
                "Confluence URL required. Set via:\n"
                "  export CONFLUENCE_URL=https://company.atlassian.net"
            )
        if not self._token:
            raise ValueError(
                "Confluence API token required. Set via:\n"
                "  export CONFLUENCE_TOKEN=<api_token>"
            )

        headers = {"Accept": "application/json"}
        if not self._user:
            headers["Authorization"] = f"Bearer {self._token}"
        api_base = self._base_url
        if self._api_version == "v2" and not api_base.endswith("/wiki"):
            api_base += "/wiki"
        self._http = httpx.Client(
            base_url=api_base,
            auth=(self._user, self._token) if self._user else None,
            headers=headers,
            timeout=60.0,
        )

        # Resolve space key to numeric ID (v2 API requires ID).
        if self._api_version == "v2" and not self.space_key.isdecimal():
            try:
                resp = self._http.get(
                    "/api/v2/spaces", params={"keys": [self.space_key]}
                )
                resp.raise_for_status()
                results = resp.json().get("results", [])
                matches = [
                    space
                    for space in results
                    if space.get("key", "").casefold() == self.space_key.casefold()
                ]
                if len(matches) != 1:
                    raise ValueError(f"Confluence space '{self.space_key}' not found")
                self.space_key = str(matches[0]["id"])
            except Exception:
                self._http.close()
                raise

        # Cache page content for read_file.
        self._page_cache: dict[str, str] = {}

    def build_manifest(self) -> list[ManifestEntry]:
        """List all pages in the space and build a manifest."""
        self._page_cache.clear()
        pages: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 250}
        endpoint = f"/api/v2/spaces/{self.space_key}/pages"
        if self._api_version == "v1":
            endpoint = "/rest/api/content"
            params.update(spaceKey=self.space_key, type="page", start=0, expand="ancestors,version")
        seen_pages: set[str] = set()

        while True:
            resp = self._http.get(endpoint, params=params)
            resp.raise_for_status()
            data = resp.json()

            results = data["results"]
            for page in results:
                page_id = str(page["id"])
                if page_id in seen_pages:
                    raise ValueError(f"Repeated Confluence page in pagination: {page_id}")
                seen_pages.add(page_id)
            pages.extend(results)

            # Handle pagination.
            next_link = data.get("_links", {}).get("next")
            if not next_link:
                break
            # Use only pagination parameters, never a server-provided host/path.
            parameter = "start" if self._api_version == "v1" else "cursor"
            next_value = dict(parse_qsl(urlsplit(next_link).query)).get(parameter)
            if not results or not next_value or str(params.get(parameter)) == next_value:
                raise ValueError("Invalid Confluence pagination link")
            if parameter == "start" and int(next_value) <= int(params["start"]):
                raise ValueError("Confluence pagination did not advance")
            params[parameter] = next_value

        pages_by_id = {str(page["id"]): page for page in pages}
        entries = [self._page_entry(page, pages_by_id) for page in pages]
        counts = Counter(entry.display_path for entry in entries)
        reserved = set(counts)
        for index, (page, entry) in enumerate(zip(pages, entries)):
            if counts[entry.display_path] > 1:
                # Rename every colliding title so API ordering cannot change identity.
                stem = entry.filename.removesuffix(self._ext) + f"_{page['id']}"
                candidate = replace(entry, filename=f"{stem}{self._ext}")
                while candidate.display_path in reserved:
                    stem += "_"
                    candidate = replace(entry, filename=f"{stem}{self._ext}")
                entry = entries[index] = candidate
                reserved.add(entry.display_path)
            self._page_cache[entry.display_path] = str(page["id"])
        entries.sort(key=lambda e: e.display_path)
        return entries

    def _page_entry(
        self, page: dict[str, Any], pages_by_id: dict[str, dict[str, Any]]
    ) -> ManifestEntry:
        page_id = str(page["id"])
        title = page["title"]
        version = page.get("version", {}).get("number", 0)
        # Plain text keeps its old checksum so existing Knowledge Bases do not re-sync.
        key = f"{page_id}:v{version}" + ("" if self.fmt == "txt" else f":{self.fmt}")
        checksum = hashlib.sha256(key.encode()).hexdigest()[:16]
        filename = self._safe_name(title) + self._ext
        path = self._page_path(page, pages_by_id)
        page_version = page.get("version", {})
        base_url = str(self._http.base_url).rstrip("/")
        return ManifestEntry(
            filename=filename,
            path=path,
            checksum=checksum,
            size=0,
            source_url=f"{base_url}/pages/viewpage.action?pageId={page_id}",
            # v2 reports the version date as createdAt, v1 as when.
            last_edited=page_version.get("createdAt") or page_version.get("when"),
        )

    def _page_path(
        self, page: dict[str, Any], pages_by_id: dict[str, dict[str, Any]]
    ) -> str:
        if self.structure != "hierarchical":
            return ""
        if self._api_version == "v1":
            return "/".join(self._safe_name(a.get("title")) for a in page.get("ancestors", []))

        ancestors: list[str] = []
        parent_id = page.get("parentId")
        seen: set[str] = set()
        while parent_id:
            parent_id = str(parent_id)
            if parent_id in seen:
                raise ValueError(f"Circular Confluence page hierarchy at page {page['id']}")
            seen.add(parent_id)
            parent = pages_by_id.get(parent_id)
            if not parent:
                break
            ancestors.append(self._safe_name(parent.get("title")))
            parent_id = parent.get("parentId")
        return "/".join(reversed(ancestors))

    @staticmethod
    def _safe_name(name: str | None) -> str:
        safe = re.sub(r'[<>:"/\\|?*]', "_", name or "Untitled").strip()
        return safe or "Untitled"

    @staticmethod
    def _entry_key(path: str, filename: str) -> str:
        return f"{path}/{filename}" if path else filename

    def read_file(self, path: str, filename: str) -> bytes:
        """Fetch a page's content and return as text."""
        page_id = self._page_cache.get(self._entry_key(path, filename))
        if not page_id:
            raise FileNotFoundError(f"Page not found: {filename}")

        if self._api_version == "v1":
            resp = self._http.get(f"/rest/api/content/{page_id}", params={"expand": "body.storage"})
        else:
            resp = self._http.get(f"/api/v2/pages/{page_id}", params={"body-format": "storage"})
        resp.raise_for_status()
        data = resp.json()

        storage = data.get("body", {}).get("storage", {}).get("value", "")
        text = _storage_to_markdown(storage) if self.fmt == "md" else _storage_to_text(storage)
        if not text:
            # Open WebUI extracts text as part of POST /files/ and answers 400
            # for a file it can get nothing out of, so uploading this would fail
            # the page on every run for as long as it exists.
            raise SourceFileUnavailable(
                "page has no text to sync (blank, or only a macro such as a "
                "children index)"
            )
        return text.encode("utf-8")

    def close(self) -> None:
        self._http.close()


def parse_confluence_source(source: str) -> dict[str, str | None]:
    """Parse a confluence:SPACEKEY source string.

    Examples:
        confluence:ENG
        confluence:https://company.atlassian.net/ENG
        confluence:ENG?structure=hierarchical
        confluence:ENG?format=md
    """
    source = source.removeprefix("confluence:")
    is_url = source.startswith(("http://", "https://"))
    parsed = urlsplit(source if is_url else f"confluence://{source}")
    base_path = ""
    space_key = parsed.netloc
    if is_url:
        base_path, _, space_key = parsed.path.rstrip("/").rpartition("/")
    if not space_key or (not is_url and parsed.path):
        raise ValueError("Invalid Confluence source. Expected: confluence:SPACEKEY")

    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    unknown = set(params) - {"structure", "format"}
    if unknown:
        raise ValueError(f"Invalid Confluence source. Unknown parameter: {min(unknown)}")
    structure = params.get("structure", "flat")
    if structure not in {"flat", "hierarchical"}:
        raise ValueError("Invalid Confluence source. Expected structure=flat or structure=hierarchical")
    fmt = params.get("format", "txt")
    if fmt not in {"txt", "md"}:
        raise ValueError("Invalid Confluence source. Expected format=txt or format=md")

    return {
        "base_url": f"{parsed.scheme}://{parsed.netloc}{base_path}" if is_url else None,
        "space_key": space_key,
        "structure": structure,
        "format": fmt,
    }
