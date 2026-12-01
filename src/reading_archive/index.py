"""SQLite FTS5 index over archived documents.

The index is a cache: ``docs/`` is the truth and :meth:`Index.reindex` rebuilds everything from
it. ``sections_fts`` is a plain (content-storing) FTS5 table so ``snippet()`` works and a replace
is a simple delete-then-insert; no external-content bookkeeping can go stale.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from reading_archive.model import Document
from reading_archive.sections import split_sections
from reading_archive.store import iter_doc_paths, read_doc

INDEX_NAME = "index.sqlite3"
# bm25 column weights, in sections_fts column order (title, heading, text). The title repeats on
# every section of its document, so weighting it up would boost every section of every "AI #N"
# post for the query "AI"; the heading is specific to the section and earns the boost.
BM25_WEIGHTS = (1.0, 3.0, 1.0)

_SCHEMA = """
create table if not exists documents (
  key text primary key,
  source text not null,
  url text not null,
  title text not null,
  author text not null,
  published text not null,
  audience text not null,
  origin text not null,
  path text,
  content_sha256 text not null
);
create index if not exists documents_url on documents(url);
create index if not exists documents_source_pub on documents(source, published);
create table if not exists sections (
  id integer primary key,
  doc_key text not null references documents(key) on delete cascade,
  ord integer not null,
  heading text not null
);
create index if not exists sections_doc on sections(doc_key);
create virtual table if not exists sections_fts using fts5(
  title, heading, text, tokenize = 'porter unicode61'
);
"""

_FTS_SYNTAX = re.compile(r'"|\b(AND|OR|NOT|NEAR)\b|\*|\^|\(|\)|:')


def build_match_query(q: str) -> str:
    """Plain words become an OR of quoted terms: BM25 still ranks documents matching more terms
    higher, but a single unmatched word (memory is fuzzy) no longer zeroes the result. A query
    that already uses FTS5 syntax is passed through untouched."""
    if _FTS_SYNTAX.search(q):
        return q
    terms = re.findall(r"\w+", q)
    return " OR ".join(f'"{t}"' for t in terms)


@dataclass(frozen=True)
class Hit:
    key: str
    source: str
    published: str
    title: str
    heading: str
    url: str
    audience: str
    snippet: str
    score: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class Index:
    def __init__(self, conn: sqlite3.Connection, root: Path) -> None:
        self.conn = conn
        self.root = root

    @classmethod
    def open(cls, root: Path) -> Index:
        conn = sqlite3.connect(root / INDEX_NAME)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma foreign_keys = on")
        conn.execute("pragma journal_mode = wal")
        conn.executescript(_SCHEMA)
        return cls(conn, root)

    def close(self) -> None:
        self.conn.close()

    # -- writes ---------------------------------------------------------------------------

    def _delete(self, key: str) -> None:
        ids = [r[0] for r in self.conn.execute("select id from sections where doc_key=?", (key,))]
        self.conn.executemany("delete from sections_fts where rowid=?", [(i,) for i in ids])
        self.conn.execute("delete from sections where doc_key=?", (key,))
        self.conn.execute("delete from documents where key=?", (key,))

    def upsert(self, doc: Document, path: Path | None = None) -> bool:
        """Index ``doc``. Returns False (no-op) when the stored hash already matches."""
        row = self.conn.execute(
            "select content_sha256, path from documents where key=?", (doc.key,)
        ).fetchone()
        rel = str(path.relative_to(self.root)) if path is not None else None
        if row and row["content_sha256"] == doc.content_sha256 and row["path"] == rel:
            return False
        with self.conn:
            self._delete(doc.key)
            self.conn.execute(
                "insert into documents values (?,?,?,?,?,?,?,?,?,?)",
                (doc.key, doc.source, doc.url, doc.title, doc.author, doc.published,
                 doc.audience, doc.origin, rel, doc.content_sha256),
            )
            for ord_, sec in enumerate(split_sections(doc.body)):
                cur = self.conn.execute(
                    "insert into sections(doc_key, ord, heading) values (?,?,?)",
                    (doc.key, ord_, sec.heading),
                )
                self.conn.execute(
                    "insert into sections_fts(rowid, title, heading, text) values (?,?,?,?)",
                    (cur.lastrowid, doc.title, sec.heading, sec.text),
                )
        return True

    def reindex(self) -> int:
        """Bring the index in line with ``docs/``: upsert every file, drop vanished keys.

        Two files carrying one key (only possible if something wrote around the index) are
        recorded in :attr:`duplicates`; the later path wins in the index and neither is deleted.
        """
        seen: dict[str, Path] = {}
        self.duplicates: list[tuple[str, Path, Path]] = []
        for p in iter_doc_paths(self.root):
            doc = read_doc(p)
            if doc.key in seen:
                self.duplicates.append((doc.key, seen[doc.key], p))
            seen[doc.key] = p
            self.upsert(doc, p)
        stale = [r[0] for r in self.conn.execute("select key from documents")
                 if r[0] not in seen]
        with self.conn:
            for key in stale:
                self._delete(key)
        return len(seen)

    # -- reads ----------------------------------------------------------------------------

    def path_for(self, key: str) -> Path | None:
        row = self.conn.execute("select path from documents where key=?", (key,)).fetchone()
        return self.root / row["path"] if row and row["path"] else None

    def get(self, key_or_url: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "select * from documents where key=? or url=? limit 1", (key_or_url, key_or_url)
        ).fetchone()

    def search(
        self,
        query: str,
        *,
        source: str | None = None,
        after: str | None = None,
        before: str | None = None,
        limit: int = 20,
    ) -> list[Hit]:
        where = ["sections_fts match ?"]
        params: list[object] = []
        if source:
            where.append("d.source = ?")
            params.append(source)
        if after:
            where.append("d.published >= ?")
            params.append(after)
        if before:
            where.append("d.published < ?")
            params.append(before)
        w = BM25_WEIGHTS
        sql = f"""
            select d.key, d.source, d.published, d.title, s.heading, d.url, d.audience,
                   snippet(sections_fts, 2, '[', ']', ' … ', 24) as snip,
                   bm25(sections_fts, {w[0]}, {w[1]}, {w[2]}) as score
            from sections_fts
            join sections s on s.id = sections_fts.rowid
            join documents d on d.key = s.doc_key
            where {" and ".join(where)}
            order by score limit ?
        """
        match = build_match_query(query)
        try:
            rows = self.conn.execute(sql, [match, *params, limit]).fetchall()
        except sqlite3.OperationalError:
            # Broken FTS syntax (an unbalanced quote): fall back to plain words.
            plain = " OR ".join(f'"{t}"' for t in re.findall(r"\w+", query))
            if not plain:
                return []
            rows = self.conn.execute(sql, [plain, *params, limit]).fetchall()
        return [
            Hit(r["key"], r["source"], r["published"], r["title"], r["heading"], r["url"],
                r["audience"], r["snip"], r["score"])
            for r in rows
        ]
