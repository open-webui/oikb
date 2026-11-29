"""Zammad connector — sync knowledge base answers from Zammad.

Auth via ZAMMAD_URL, ZAMMAD_TOKEN env vars (or an `auth:` block with
base_url / token). The token needs the `knowledge_base.reader` permission,
or `knowledge_base.editor` to see drafts and archived answers.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl

import httpx

from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable

STATES = ("published", "internal", "draft", "archived")

_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|h[1-6]|li|ul|ol|tr|blockquote|pre|table)\s*>", re.I)
_CELL = re.compile(r"</t[dh]\s*>(?!\s*</tr)", re.I)
_TAG = re.compile(r"<[^>]+>")
_INLINE_SPACE = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_PRE = re.compile(r"<pre[^>]*>(.*?)</pre>", re.S | re.I)
_PARKED = re.compile("\x00(\\d+)\x00")


def _html_to_text(body: str) -> str:
    # Code blocks are parked so the whitespace pass keeps their indentation.
    parked: list[str] = []

    def _park(match: re.Match) -> str:
        parked.append(html.unescape(_TAG.sub("", match.group(1))).strip("\n"))
        return f"\n\x00{len(parked) - 1}\x00\n"

    text = _PRE.sub(_park, body or "")
    text = _CELL.sub(" | ", text)
    text = _BREAK.sub("\n", text)
    text = html.unescape(_TAG.sub("", text))
    lines = (_INLINE_SPACE.sub(" ", line).strip() for line in text.split("\n"))
    text = _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
    return _PARKED.sub(lambda m: parked[int(m.group(1))], text)


def _safe_name(name: str | None) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name or "Untitled").strip() or "Untitled"


def _has_passed(timestamp: str | None) -> bool:
    return bool(timestamp) and datetime.fromisoformat(timestamp) <= datetime.now(timezone.utc)


def _answer_state(answer: dict[str, Any]) -> str:
    if _has_passed(answer.get("archived_at")):
        return "archived"
    if _has_passed(answer.get("published_at")):
        return "published"
    if _has_passed(answer.get("internal_at")):
        return "internal"
    return "draft"


class ZammadConnector(BaseConnector):
    """Sync answers from a Zammad knowledge base."""

    def __init__(self, base_url: str | None = None, token: str | None = None, states: list[str] | None = None):
        self._base_url = (base_url or os.environ.get("ZAMMAD_URL", "")).rstrip("/")
        self._token = token or os.environ.get("ZAMMAD_TOKEN", "")
        if not self._base_url or not self._token:
            raise ValueError("Zammad credentials required. Set ZAMMAD_URL and ZAMMAD_TOKEN.")
        if not self._base_url.startswith(("http://", "https://")):
            self._base_url = f"https://{self._base_url}"
        self._states = set(states or ["published"])
        self._http = httpx.Client(
            base_url=f"{self._base_url}/api/v1",
            headers={"Authorization": f"Token token={self._token}"},
            timeout=30.0,
        )
        self._cache: dict[str, tuple[int, int, int, int, str]] = {}

    def build_manifest(self) -> list[ManifestEntry]:
        self._cache.clear()
        resp = self._http.post("/knowledge_bases/init")
        resp.raise_for_status()
        assets = resp.json()
        categories = assets.get("KnowledgeBaseCategory", {})
        answers = assets.get("KnowledgeBaseAnswer", {})
        kb_locales = assets.get("KnowledgeBaseLocale", {})
        is_multilingual = len(kb_locales) > 1
        locale_names = self._locale_names(kb_locales) if is_multilingual else {}

        category_titles: dict[tuple[int, int], str] = {}
        any_locale_titles: dict[int, str] = {}
        for translation in assets.get("KnowledgeBaseCategoryTranslation", {}).values():
            category_titles[(translation["category_id"], translation["kb_locale_id"])] = translation.get("title", "")
            any_locale_titles.setdefault(translation["category_id"], translation.get("title", ""))

        def category_path(category_id: int | None, kb_locale_id: int) -> list[str]:
            parts: list[str] = []
            while category_id:
                title = category_titles.get((category_id, kb_locale_id)) or any_locale_titles.get(category_id)
                parts.append(_safe_name(title))
                category_id = categories[str(category_id)].get("parent_id")
            return list(reversed(parts))

        entries: list[ManifestEntry] = []
        for translation in assets.get("KnowledgeBaseAnswerTranslation", {}).values():
            answer = answers[str(translation["answer_id"])]
            if _answer_state(answer) not in self._states:
                continue
            category = categories[str(answer["category_id"])]
            kb_locale_id = translation["kb_locale_id"]
            parts = category_path(answer["category_id"], kb_locale_id)
            if is_multilingual:
                parts.insert(0, locale_names[kb_locale_id])
            title = translation.get("title") or "Untitled"
            filename = f"{answer['id']}_{_safe_name(title)[:50]}.txt"
            checksum = hashlib.sha256(
                f"{answer['id']}:{answer.get('updated_at', '')}:{translation.get('updated_at', '')}".encode()
            ).hexdigest()[:16]
            entry = ManifestEntry(filename=filename, path="/".join(parts), checksum=checksum, size=0)
            entries.append(entry)
            self._cache[entry.display_path] = (
                category["knowledge_base_id"],
                answer["id"],
                translation["id"],
                translation["content_id"],
                title,
            )
        entries.sort(key=lambda e: e.display_path)
        return entries

    def _locale_names(self, kb_locales: dict[str, Any]) -> dict[int, str]:
        """Map KB locale ids to locale codes (e.g. de-de). The REST API has no locale list, GraphQL does."""
        resp = self._http.post(f"{self._base_url}/graphql", json={"query": "{ locales { id locale } }"})
        resp.raise_for_status()
        system_locales = {
            int(locale["id"].rsplit("/", 1)[-1]): locale["locale"] for locale in resp.json()["data"]["locales"]
        }
        return {kb_locale["id"]: system_locales[kb_locale["system_locale_id"]] for kb_locale in kb_locales.values()}

    def read_file(self, path: str, filename: str) -> bytes:
        key = f"{path}/{filename}" if path else filename
        cached = self._cache.get(key)
        if not cached:
            raise FileNotFoundError(f"Answer not found: {filename}")
        kb_id, answer_id, translation_id, content_id, title = cached
        resp = self._http.get(
            f"/knowledge_bases/{kb_id}/answers/{answer_id}",
            params={"include_contents": translation_id},
        )
        resp.raise_for_status()
        contents = resp.json().get("assets", {}).get("KnowledgeBaseAnswerTranslationContent", {})
        content = contents.get(str(content_id))
        if content is None:
            raise SourceFileUnavailable(f"Zammad returned no content for answer {answer_id}")
        return f"# {title}\n\n{_html_to_text(content.get('body'))}".encode("utf-8")

    def close(self) -> None:
        self._http.close()


def parse_zammad_source(source: str) -> dict[str, Any]:
    """Parse a zammad: source string.

    Examples:
        zammad:
        zammad:https://support.example.com
        zammad:support.example.com?states=published,internal
    """
    source = source.removeprefix("zammad:")
    location, _, query = source.partition("?")
    params = dict(parse_qsl(query, keep_blank_values=True))
    unknown = set(params) - {"states"}
    if unknown:
        raise ValueError(f"Invalid Zammad source. Unknown parameter: {min(unknown)}")
    states = None
    if "states" in params:
        states = [state.strip() for state in params["states"].split(",") if state.strip()]
        if any(state not in STATES for state in states):
            raise ValueError(
                "Invalid Zammad source. Expected states=published, internal, draft or archived, comma-separated"
            )
    return {"base_url": location or None, "states": states}
