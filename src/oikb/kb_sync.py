"""Sync all configured sources for a KB with one complete manifest."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from dataclasses import replace
from typing import Callable

from oikb.client import OikbClient
from oikb.connectors import BaseConnector, ManifestEntry
from oikb.sync import SyncCancelled, SyncResult, build_manifest_filter, parse_size, run_sync


def group_entries_by_kb(entries: list[dict]) -> list[list[dict]]:
    groups: dict[str, list[dict]] = {}
    for entry in entries:
        if not entry.get("source") or not entry.get("kb-id"):
            raise ValueError("Each source requires source and kb-id")
        if not isinstance(entry.get("process", True), bool):
            raise ValueError(f"process must be true or false (source {entry['source']})")
        group = groups.setdefault(entry["kb-id"], [])
        if group and any(entry.get(key) != group[0].get(key) for key in ("url", "token")):
            raise ValueError(f"Sources for KB {entry['kb-id']} must use the same url and token")
        if group and entry.get("process", True) != group[0].get("process", True):
            raise ValueError(f"Sources for KB {entry['kb-id']} must use the same process setting")
        group.append(entry)
    return list(groups.values())


class _CombinedConnector(BaseConnector):
    def __init__(
        self,
        manifest: list[ManifestEntry],
        routes: dict[tuple[str, str], tuple[BaseConnector, str]],
    ):
        self._manifest = manifest
        self._routes = routes

    def build_manifest(self) -> list[ManifestEntry]:
        return self._manifest

    def read_file(self, path: str, filename: str) -> bytes:
        connector, original_path = self._routes[(path, filename)]
        return connector.read_file(original_path, filename)


class _SourceHeaderConnector(BaseConnector):
    def __init__(self, inner: BaseConnector):
        self._inner = inner
        self._headers: dict[tuple[str, str], bytes] = {}

    @property
    def cancel_requested(self) -> Callable[[], bool] | None:
        return self._inner.cancel_requested

    @cancel_requested.setter
    def cancel_requested(self, value: Callable[[], bool] | None) -> None:
        self._inner.cancel_requested = value

    def build_manifest(self) -> list[ManifestEntry]:
        manifest: list[ManifestEntry] = []
        for item in self._inner.build_manifest():
            lines: list[str] = []
            if item.source_url:
                lines.append(f"Source: {item.source_url}")
            if item.last_edited:
                lines.append(f"Last edited: {item.last_edited}")
            is_text = item.filename.endswith((".txt", ".md"))
            if not lines or not is_text:
                manifest.append(item)
                continue
            header = "\n".join(lines) + "\n\n"
            self._headers[(item.path, item.filename)] = header.encode()
            checksum = hashlib.sha256(f"{item.checksum}\n{header}".encode()).hexdigest()[:16]
            manifest.append(replace(item, checksum=checksum))
        return manifest

    def read_file(self, path: str, filename: str) -> bytes:
        content = self._inner.read_file(path, filename)
        header = self._headers.get((path, filename))
        if not content or header is None:
            return content
        return header + content

    def close(self) -> None:
        self._inner.close()


def run_entries_sync(
    client: OikbClient,
    entries: list[dict],
    *,
    resolve_connector: Callable[..., BaseConnector],
    dry_run: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    max_file_size: str | None = None,
    concurrency: int = 1,
    cancel_requested: Callable[[], bool] | None = None,
) -> SyncResult:
    """Scan and filter every source before allowing a KB-wide diff or deletion.

    Filters apply to source paths. target-path adds a destination directory;
    multi-source Confluence entries default to their space key as a prefix.
    ExitStack owns connectors, including when resolution or scanning fails.
    """
    groups = group_entries_by_kb(entries)
    if len(groups) != 1:
        raise ValueError("Expected sources for exactly one KB")
    manifest: list[ManifestEntry] = []
    routes: dict[tuple[str, str], tuple[BaseConnector, str]] = {}
    with ExitStack() as stack:
        for entry in entries:
            if cancel_requested and cancel_requested():
                raise SyncCancelled("sync cancelled")
            prefix = entry.get("target-path", "")
            if "target-path" not in entry and len(entries) > 1 and entry["source"].startswith("confluence:"):
                from oikb.connectors.confluence import parse_confluence_source
                prefix = parse_confluence_source(entry["source"])["space_key"]
            if not isinstance(prefix, str) or (prefix and any(
                part in {"", ".", ".."} for part in prefix.split("/")
            )) or "\\" in prefix:
                raise ValueError("target-path must be a relative directory path")
            filters = entry.get("filter") or {}
            manifest_filter = build_manifest_filter(
                include=filters.get("include"),
                exclude=filters.get("exclude"),
                max_size=parse_size(filters.get("max-size") or max_file_size),
            )
            connector = stack.enter_context(resolve_connector(
                entry["source"], branch=entry.get("branch"), path=entry.get("path"),
                auth=entry.get("auth", {}),
            ))
            if entry.get("include-source-header"):
                connector = _SourceHeaderConnector(connector)
            if cancel_requested is not None:
                connector.cancel_requested = cancel_requested
            source_manifest = connector.build_manifest()
            if manifest_filter:
                source_manifest = manifest_filter(source_manifest)
            for item in source_manifest:
                path = "/".join(p for p in (prefix, item.path) if p)
                key = (path, item.filename)
                if key in routes:
                    raise ValueError(f"Duplicate manifest path: {path}/{item.filename}. Set distinct target-path values.")
                routes[key] = (connector, item.path)
                manifest.append(replace(item, path=path))

        return run_sync(
            client=client,
            connector=_CombinedConnector(manifest, routes),
            kb_id=entries[0]["kb-id"],
            dry_run=dry_run,
            verbose=verbose,
            quiet=quiet,
            concurrency=max(entry.get("concurrency", concurrency) for entry in entries),
            cancel_requested=cancel_requested,
            process=entries[0].get("process", True),
        )
