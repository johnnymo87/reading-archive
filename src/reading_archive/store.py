"""Markdown document files under ``<root>/docs``.

Layout: ``docs/<source>/<YYYY>/<YYYY-MM-DD>-<slug>.md`` (``undated/`` when the date is unknown).
Front matter is one ``key: <json value>`` line per field between ``---`` fences. JSON scalars are
valid YAML, so the files read cleanly in any markdown tool, and parsing needs no YAML library.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

from reading_archive.model import FIELDS, Document

_SLUG_MAX = 60


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:_SLUG_MAX].rstrip("-") or "untitled"


def doc_path(root: Path, doc: Document) -> Path:
    base = root / "docs" / slugify(doc.source)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc.published or ""):
        return base / doc.published[:4] / f"{doc.published}-{slugify(doc.title)}.md"
    return base / "undated" / f"{slugify(doc.title)}-{_short(doc.key)}.md"


def _short(key: str) -> str:
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()[:8]


def render(doc: Document) -> str:
    lines = ["---"]
    lines += [f"{name}: {json.dumps(getattr(doc, name), ensure_ascii=False)}" for name in FIELDS]
    lines.append(f"content_sha256: {json.dumps(doc.content_sha256)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + doc.body


def parse(text: str) -> Document:
    if not text.startswith("---\n"):
        raise ValueError("missing front matter")
    end = text.index("\n---\n", 4)
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        name, _, value = line.partition(": ")
        meta[name] = json.loads(value)
    body = text[end + len("\n---\n") :]
    body = body[1:] if body.startswith("\n") else body
    return Document(**{name: meta[name] for name in FIELDS}, body=body)


def read_doc(path: Path) -> Document:
    return parse(path.read_text(encoding="utf-8"))


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def find_by_key(root: Path, source: str, key: str) -> Path | None:
    """Locate an existing file for ``key`` (it may sit under an old title or date)."""
    needle = f"key: {json.dumps(key, ensure_ascii=False)}\n"
    base = root / "docs" / slugify(source)
    if not base.is_dir():
        return None
    for p in base.rglob("*.md"):
        with p.open(encoding="utf-8") as fh:
            head = fh.read(4096)
        if needle in head:
            return p
    return None


def write_doc(
    root: Path, doc: Document, *, existing: Path | None = None, search: bool = True
) -> tuple[Path, bool]:
    """Write ``doc``; return ``(path, changed)``. Unchanged content is not rewritten.

    ``existing`` is the file currently holding this key, if the caller already knows it (the
    index does); otherwise, with ``search``, it is found by scanning the source's files (O(n), so
    bulk callers go through :func:`reading_archive.archive.save`, which asks the index instead).
    A retitled/redated document is moved, not duplicated.
    """
    target = doc_path(root, doc)
    if existing is not None and existing.exists():
        old: Path | None = existing
    else:
        old = find_by_key(root, doc.source, doc.key) if search else None
    if old is not None:
        try:
            if read_doc(old).content_sha256 == doc.content_sha256 and old == target:
                return target, False
        except (ValueError, KeyError, json.JSONDecodeError):
            pass
    if target.exists() and target != old:
        # A different document already owns this filename (same date + title): disambiguate.
        try:
            if read_doc(target).key != doc.key:
                target = target.with_name(f"{target.stem}-{_short(doc.key)}.md")
        except (ValueError, KeyError, json.JSONDecodeError):
            pass
    _atomic_write(target, render(doc))
    if old is not None and old != target:
        old.unlink(missing_ok=True)
    return target, True


def iter_docs(root: Path) -> Iterator[Document]:
    for p in sorted((root / "docs").rglob("*.md")):
        yield read_doc(p)


def iter_doc_paths(root: Path) -> Iterator[Path]:
    yield from sorted((root / "docs").rglob("*.md"))
