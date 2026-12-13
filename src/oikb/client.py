"""HTTP client wrapping the Open WebUI Knowledge Base sync API."""

from __future__ import annotations

import json
import mimetypes
import os
from typing import Any

import httpx


# Python 3.11 has no .md entry and slim images ship no /etc/mime.types, so a
# Markdown upload went out as application/octet-stream and Open WebUI handed it
# to its document extraction engine (Docling, Tika) instead of reading it as text.
_TEXT_TYPES = {".md": "text/markdown", ".markdown": "text/markdown"}


def _content_type(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    return mimetypes.guess_type(filename)[0] or _TEXT_TYPES.get(ext, "application/octet-stream")


class OikbClient:
    """Stateless HTTP client for the Open WebUI KB API.

    All methods are synchronous — httpx handles connection pooling internally.
    """

    def __init__(self, base_url: str, token: str, timeout: float = 120.0):
        self._base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=f"{self._base_url}/api/v1",
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    def __enter__(self) -> OikbClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def get_health(self) -> None:
        """GET /health — check that Open WebUI is up."""
        resp = self._http.get(f"{self._base_url}/health")
        resp.raise_for_status()

    # ── Sync API ────────────────────────────────────────────────

    def sync_diff(
        self,
        kb_id: str,
        manifest: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """POST /knowledge/{id}/sync/diff — compute diff from manifest."""
        resp = self._http.post(
            f"/knowledge/{kb_id}/sync/diff",
            json={"manifest": manifest},
        )
        resp.raise_for_status()
        return resp.json()

    def sync_cleanup(
        self,
        kb_id: str,
        file_ids: list[str],
        dir_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """POST /knowledge/{id}/sync/cleanup — remove stale files and dirs."""
        payload: dict[str, Any] = {"file_ids": file_ids}
        if dir_ids:
            payload["dir_ids"] = dir_ids
        resp = self._http.post(
            f"/knowledge/{kb_id}/sync/cleanup",
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    # ── File upload ─────────────────────────────────────────────

    def upload_file(
        self,
        file_content: bytes,
        filename: str,
        kb_id: str,
        file_hash: str,
        directory_id: str | None = None,
        process: bool = True,
    ) -> dict[str, Any]:
        """POST /files/ — upload a single file to the KB.

        With process=False the file is stored without extraction or embedding,
        then linked to the KB explicitly.
        """

        metadata: dict[str, Any] = {
            "knowledge_id": kb_id,
            "file_hash": file_hash,
        }
        if directory_id:
            metadata["directory_id"] = directory_id

        resp = self._http.post(
            "/files/",
            params=None if process else {"process": "false"},
            files={"file": (filename, file_content, _content_type(filename))},
            data={"metadata": json.dumps(metadata)},
        )
        resp.raise_for_status()
        uploaded = resp.json()
        if not process:
            self._link_unprocessed_file(uploaded["id"], filename, kb_id, directory_id)
        return uploaded

    def _link_unprocessed_file(
        self,
        file_id: str,
        filename: str,
        kb_id: str,
        directory_id: str | None,
    ) -> None:
        # Open WebUI only links a file to a KB once it has extracted content, so
        # store a tiny stub instead. It must be unique per file: Open WebUI
        # rejects identical content within one KB collection.
        stub = f"{filename} (stored without content extraction; file id {file_id})"
        link: dict[str, Any] = {"file_id": file_id}
        if directory_id:
            link["directory_id"] = directory_id
        try:
            resp = self._http.post(f"/files/{file_id}/data/content/update", json={"content": stub})
            resp.raise_for_status()
            resp = self._http.post(f"/knowledge/{kb_id}/file/add", json=link)
            resp.raise_for_status()
        except Exception:
            try:
                self._http.delete(f"/files/{file_id}")
            except httpx.HTTPError:
                pass
            raise

    def get_file_status(self, file_id: str) -> str | None:
        """GET /files/{id}/process/status — processing state, None if the file is gone."""
        resp = self._http.get(f"/files/{file_id}/process/status")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json().get("status")

    def get_file_error(self, file_id: str) -> str | None:
        """GET /files/{id} — the reason Open WebUI stored for a failed file."""
        resp = self._http.get(f"/files/{file_id}")
        resp.raise_for_status()
        return (resp.json().get("data") or {}).get("error")

    def add_file_to_kb(
        self,
        kb_id: str,
        file_id: str,
        directory_id: str | None = None,
    ) -> dict[str, Any]:
        """POST /knowledge/{id}/file/add — link an existing file to a KB."""
        payload: dict[str, Any] = {"file_id": file_id}
        if directory_id:
            payload["directory_id"] = directory_id
        resp = self._http.post(f"/knowledge/{kb_id}/file/add", json=payload)
        resp.raise_for_status()
        return resp.json()

    # ── Directory management ────────────────────────────────────

    def create_directory(
        self,
        kb_id: str,
        name: str,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """POST /knowledge/{id}/dirs/create — create a directory."""
        payload: dict[str, Any] = {"name": name}
        if parent_id:
            payload["parent_id"] = parent_id
        resp = self._http.post(
            f"/knowledge/{kb_id}/dirs/create",
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    # ── KB management ───────────────────────────────────────────

    def reset_kb(
        self,
        kb_id: str,
        include_directories: bool = True,
    ) -> dict[str, Any]:
        """POST /knowledge/{id}/reset — reset the KB."""
        resp = self._http.post(
            f"/knowledge/{kb_id}/reset",
            params={"include_directories": include_directories},
        )
        resp.raise_for_status()
        return resp.json()

    def get_kb(self, kb_id: str) -> dict[str, Any]:
        """GET /knowledge/{id} — get KB metadata.

        Note: this endpoint returns metadata only. Its ``files`` field is a
        server-hydrated convenience that some Open WebUI versions return as
        null; use ``list_kb_files``/``count_kb_files`` for the file list.
        """
        resp = self._http.get(f"/knowledge/{kb_id}")
        resp.raise_for_status()
        return resp.json()

    def list_kb_files(self, kb_id: str) -> list[dict[str, Any]]:
        """GET /knowledge/{id}/files — list files in a KB."""
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self._http.get(f"/knowledge/{kb_id}/files", params={"page": page})
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", [])
            files.extend(items)
            if not items or len(files) >= data.get("total", 0):
                return files
            page += 1

    def count_kb_files(self, kb_id: str) -> int:
        """GET /knowledge/{id}/files — total file count for a KB."""
        resp = self._http.get(f"/knowledge/{kb_id}/files")
        resp.raise_for_status()
        return resp.json().get("total", 0)
