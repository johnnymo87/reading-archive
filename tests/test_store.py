from __future__ import annotations

from pathlib import Path

import pytest

from reading_archive.config import ArchiveRootMissing, archive_root
from reading_archive.store import doc_path, iter_docs, read_doc, write_doc
from tests.conftest import make_doc


def test_archive_root_requires_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("READING_ARCHIVE_ROOT", str(tmp_path / "missing"))
    with pytest.raises(ArchiveRootMissing):
        archive_root()
    assert not (tmp_path / "missing").exists()  # never created

    (tmp_path / "bare").mkdir()
    monkeypatch.setenv("READING_ARCHIVE_ROOT", str(tmp_path / "bare"))
    with pytest.raises(ArchiveRootMissing):
        archive_root()


def test_write_read_roundtrip(root: Path) -> None:
    doc = make_doc(title='Quotes "and: colons"\nnewline')
    path, changed = write_doc(root, doc)
    assert changed
    assert path == root / "docs/zvi/2026/2026-09-10-quotes-and-colons-newline.md"
    back = read_doc(path)
    assert back == doc
    assert back.content_sha256 == doc.content_sha256


def test_write_is_idempotent_and_detects_change(root: Path) -> None:
    doc = make_doc()
    path, changed = write_doc(root, doc)
    mtime = path.stat().st_mtime_ns
    _, changed2 = write_doc(root, make_doc())
    assert not changed2
    assert path.stat().st_mtime_ns == mtime
    _, changed3 = write_doc(root, make_doc(body="edited body\n"))
    assert changed3
    assert read_doc(path).body == "edited body\n"


def test_retitled_document_moves_not_duplicates(root: Path) -> None:
    write_doc(root, make_doc(title="Old title"))
    write_doc(root, make_doc(title="New title"))
    docs = list(iter_docs(root))
    assert [d.title for d in docs] == ["New title"]


def test_doc_path_falls_back_for_unknown_date(root: Path) -> None:
    p = doc_path(root, make_doc(published="", title="x"))
    assert p.parent.name == "undated"
