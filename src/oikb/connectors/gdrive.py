"""Google Drive connector — sync a Drive folder to a Knowledge Base.

Requires: pip install oikb[gdrive]
Exports Google Docs as markdown, Sheets as CSV, Slides as text.
"""

from __future__ import annotations

import hashlib
import os
from collections import Counter
from dataclasses import replace
from typing import Any

from oikb.connectors import BaseConnector, ManifestEntry

# Google Docs MIME types that need export.
_EXPORT_MIMES: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
}

# Non-file Google app MIME types to skip.
_SKIP_MIMES = frozenset({
    "application/vnd.google-apps.form",
    "application/vnd.google-apps.map",
    "application/vnd.google-apps.site",
    "application/vnd.google-apps.shortcut",
})


class GDriveConnector(BaseConnector):
    """Sync files from a Google Drive folder.

    Args:
        folder_id:            Drive folder ID.
        service_account_file: Path to service account JSON
                              (or GOOGLE_APPLICATION_CREDENTIALS env var).
    """

    def __init__(
        self,
        folder_id: str,
        service_account_file: str | None = None,
    ):
        try:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build
        except ImportError:
            raise ImportError(
                "Google Drive connector requires google-api-python-client and google-auth. "
                "Install with: pip install oikb[gdrive]"
            )

        self.folder_id = folder_id

        creds_file = service_account_file or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if not creds_file:
            raise ValueError(
                "Google service account credentials required. Set via:\n"
                "  export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json"
            )

        creds = service_account.Credentials.from_service_account_file(
            creds_file,
            scopes=["https://www.googleapis.com/auth/drive.readonly"],
        )
        self._service = build("drive", "v3", credentials=creds)
        self._cache: dict[tuple[str, str], tuple[str, str]] = {}

    def build_manifest(self) -> list[ManifestEntry]:
        """List all files in the folder recursively."""
        raw_entries: list[tuple[str, str, ManifestEntry]] = []
        self._walk_folder(self.folder_id, "", raw_entries)
        counts = Counter((entry.path, entry.filename) for _, _, entry in raw_entries)
        reserved = set(counts)
        self._cache = {}
        entries: list[ManifestEntry] = []
        for file_id, mime, entry in raw_entries:
            key = (entry.path, entry.filename)
            if counts[key] > 1:
                stem, ext = os.path.splitext(entry.filename)
                stem = f"{stem}_{file_id}"
                while (entry.path, f"{stem}{ext}") in reserved:
                    stem += "_"
                entry = replace(entry, filename=f"{stem}{ext}")
                key = (entry.path, entry.filename)
                reserved.add(key)
            self._cache[key] = (file_id, mime)
            entries.append(entry)
        entries.sort(key=lambda e: e.display_path)
        return entries

    def _walk_folder(
        self,
        folder_id: str,
        relative_prefix: str,
        raw_entries: list[tuple[str, str, ManifestEntry]],
    ) -> None:
        """Recursively list files in a Drive folder."""
        page_token = None

        while True:
            resp = (
                self._service.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType, md5Checksum, modifiedTime, size)",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )

            for item in resp.get("files", []):
                mime = item["mimeType"]

                if mime in _SKIP_MIMES:
                    continue

                if mime == "application/vnd.google-apps.folder":
                    # Recurse into subfolders.
                    folder_name = item["name"].replace("/", "_")
                    sub_prefix = f"{relative_prefix}/{folder_name}" if relative_prefix else folder_name
                    self._walk_folder(item["id"], sub_prefix, raw_entries)
                    continue

                # Determine filename (add extension for exported types).
                filename = item["name"].replace("/", "_")
                if mime in _EXPORT_MIMES:
                    _, ext = _EXPORT_MIMES[mime]
                    if not filename.endswith(ext):
                        filename += ext

                # Use md5 checksum for native files, hash modifiedTime for Google Docs.
                checksum = item.get("md5Checksum") or hashlib.sha256(
                    item.get("modifiedTime", "").encode()
                ).hexdigest()[:16]

                raw_entries.append(
                    (
                        item["id"],
                        mime,
                        ManifestEntry(
                            filename=filename,
                            path=relative_prefix,
                            checksum=checksum,
                            size=int(item.get("size", 0)),
                        ),
                    )
                )

            page_token = resp.get("nextPageToken")
            if not page_token:
                break

    def read_file(self, path: str, filename: str) -> bytes:
        """Download or export a file from Drive."""
        cached = self._cache.get((path, filename))
        if not cached:
            raise FileNotFoundError(f"File not found in Drive: {path}/{filename}")
        file_id, mime = cached

        if mime in _EXPORT_MIMES:
            export_mime, _ = _EXPORT_MIMES[mime]
            return (
                self._service.files()
                .export(fileId=file_id, mimeType=export_mime)
                .execute()
            )

        return (
            self._service.files()
            .get_media(fileId=file_id, supportsAllDrives=True)
            .execute()
        )


def parse_gdrive_source(source: str) -> dict[str, str | None]:
    """Parse a gdrive:folder-id source string."""
    folder_id = source.removeprefix("gdrive:")
    if not folder_id:
        raise ValueError("Invalid Google Drive source. Expected: gdrive:<folder-id>")
    return {"folder_id": folder_id}
