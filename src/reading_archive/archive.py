"""The one write path: file first (the truth), then the index."""

from __future__ import annotations

from pathlib import Path

from reading_archive.index import Index
from reading_archive.model import Document
from reading_archive.store import write_doc


def save(idx: Index, doc: Document) -> tuple[Path, bool]:
    """Write ``doc`` and index it. Returns ``(path, changed)``.

    The index says where the key currently lives, so a bulk sync never scans ``docs/``. A key the
    index has never seen is treated as new; run ``ra reindex`` first if ``docs/`` was edited
    behind the index's back (reindex reports any duplicate keys that slipped through).
    """
    path, changed = write_doc(idx.root, doc, existing=idx.path_for(doc.key), search=False)
    idx.upsert(doc, path)
    return path, changed
