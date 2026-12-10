from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest

from oikb import sync
from oikb.connectors import BaseConnector, ManifestEntry, SourceFileUnavailable, SourceFileUnreadable
from oikb.history import SyncHistory


class _Source(BaseConnector):
    def __init__(self, content: bytes | Exception) -> None:
        self.content = content

    def build_manifest(self) -> list[ManifestEntry]:
        return [ManifestEntry("report.txt", "", "new-checksum", 0)]

    def read_file(self, path: str, filename: str) -> bytes:
        if isinstance(self.content, Exception):
            raise self.content
        return self.content


def _client() -> Mock:
    client = Mock()
    client.sync_diff.side_effect = lambda kb_id, manifest: {
        "modified": [{"filename": "report.txt", "path": "", "stale_file_id": "old-file"}],
    }
    client.upload_file.return_value = {"id": "new-file"}
    return client


@pytest.fixture
def history(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sync, "SyncHistory", lambda: SyncHistory(tmp_path / "history.db"))
    history = SyncHistory(tmp_path / "history.db")
    yield history
    history.close()


def test_modified_file_replaces_its_old_copy_once_it_is_read(history: SyncHistory) -> None:
    client = _client()

    result = sync.run_sync(client, _Source(b"new text"), "kb", quiet=True)

    assert result.modified == 1
    assert [call[0] for call in client.method_calls[-2:]] == ["sync_cleanup", "upload_file"]
    client.sync_cleanup.assert_called_once_with("kb", ["old-file"])


def test_modified_file_keeps_its_old_copy_when_it_cannot_be_read(history: SyncHistory) -> None:
    client = _client()

    result = sync.run_sync(client, _Source(SourceFileUnavailable("source is down")), "kb", quiet=True)

    assert result.modified == 0 and len(result.warnings) == 1
    client.sync_cleanup.assert_not_called()
    client.upload_file.assert_not_called()
    assert history.failed_uploads() == []


def test_modified_file_that_is_now_empty_still_loses_its_old_copy(history: SyncHistory) -> None:
    client = _client()

    sync.run_sync(client, _Source(b""), "kb", quiet=True)

    client.sync_cleanup.assert_called_once_with("kb", ["old-file"])
    client.upload_file.assert_not_called()


def _renamed_sync(history: SyncHistory, read_file=None) -> tuple[Mock, sync.SyncResult]:
    """old.txt is unchanged in the Knowledge Base, changed.txt changed, new.txt was never there."""
    kept = ManifestEntry("old.md", "docs", "same", 0, previous_filename="old.txt")
    changed = replace(kept, filename="changed.md", previous_filename="changed.txt")
    new = replace(kept, filename="new.md", previous_filename="new.txt")
    source = _Source(b"markdown")
    source.build_manifest = lambda: [kept, changed, new]
    if read_file:
        source.read_file = read_file
    client = Mock()
    client.upload_file.return_value = {"id": "file"}
    client.sync_diff.side_effect = [
        {"added": [{"filename": "new.txt", "path": "docs"}],
         "modified": [{"filename": "changed.txt", "path": "docs", "stale_file_id": "c"}]},
        {"added": [{"filename": "changed.md", "path": "docs"}, {"filename": "new.md", "path": "docs"}],
         "deleted": [{"file_id": "c", "filename": "changed.txt"}, {"file_id": "gone", "filename": "gone.txt"}],
         "directory_map": {"docs": "d"}},
    ]
    return client, sync.run_sync(client, source, "kb", quiet=True)


def test_renamed_file_keeps_its_previous_name_while_unchanged_in_the_kb(history: SyncHistory) -> None:
    client, result = _renamed_sync(history)

    asked, final = [[e["filename"] for e in call.args[1]] for call in client.sync_diff.call_args_list]
    assert asked == ["old.txt", "changed.txt", "new.txt"]
    assert final == ["old.txt", "changed.md", "new.md"]
    assert result.added == 2 and result.deleted == 1
    assert [call.kwargs["filename"] for call in client.upload_file.call_args_list] == ["changed.md", "new.md"]
    # The file gone from the source is removed up front, the renamed file's old copy just before its upload.
    assert [call.args[1] for call in client.sync_cleanup.call_args_list] == [["gone"], ["c"]]


def test_renamed_file_keeps_its_old_copy_when_it_cannot_be_read(history: SyncHistory) -> None:
    def read_file(path: str, filename: str) -> bytes:
        if filename == "changed.md":
            raise SourceFileUnavailable("Docling request failed")
        return b"markdown"

    client, result = _renamed_sync(history, read_file)

    assert result.added == 1 and len(result.warnings) == 1
    assert [call.args[1] for call in client.sync_cleanup.call_args_list] == [["gone"]]


def test_sync_without_renamed_files_asks_for_one_diff(history: SyncHistory) -> None:
    client = _client()

    sync.run_sync(client, _Source(b"text"), "kb", quiet=True)

    client.sync_diff.assert_called_once()


def test_unreadable_file_is_listed_as_failed_and_skipped_until_it_changes(history: SyncHistory) -> None:
    client = _client()
    source = _Source(SourceFileUnreadable("Docling returned no text"))

    sync.run_sync(client, source, "kb", quiet=True)

    assert [(entry["filename"], entry["error"]) for entry in history.failed_uploads("kb")] == [
        ("report.txt", "Docling returned no text"),
    ]

    source.read_file = Mock(side_effect=AssertionError("must not be read again"))
    result = sync.run_sync(client, source, "kb", quiet=True)

    assert result.skipped_failed == 1
    client.sync_cleanup.assert_not_called()
    client.upload_file.assert_not_called()
