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

from reading_archive.config import SENTINEL_NAME, ArchiveRootMissing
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

_MD_LINK = re.compile(r"\]\((?:[^()\s]|\([^()\s]*\))*\)")
_BARE_URL = re.compile(r"<?https?://\S+>?")


def searchable_text(md: str) -> str:
    """What gets indexed: the markdown minus link targets and bare URLs.

    ``docs/`` keeps the URLs. Indexed, they were 11% of all text and pure noise: a Zvi roundup
    ranked first for "cold email" because a link *target* was ``.../how-a-cold-email-...``.
    """
    return _BARE_URL.sub(" ", _MD_LINK.sub("]", md))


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
        if not (root / SENTINEL_NAME).is_file():
            raise ArchiveRootMissing(f"{root}/{SENTINEL_NAME} sentinel not found")
        conn = sqlite3.connect(root / INDEX_NAME, timeout=60)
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

    def delete(self, key: str) -> None:
        with self.conn:
            self._delete(key)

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
            self._insert(doc, path)
        return True

    def _insert(self, doc: Document, path: Path | None) -> None:
        rel = str(path.relative_to(self.root)) if path is not None else None
        self.conn.execute(
            "insert into documents values (?,?,?,?,?,?,?,?,?,?)",
            (doc.key, doc.source, doc.url, doc.title, doc.author, doc.published,
             doc.audience, doc.origin, rel, doc.content_sha256),
        )
        for ord_, sec in enumerate(split_sections(searchable_text(doc.body))):
            cur = self.conn.execute(
                "insert into sections(doc_key, ord, heading) values (?,?,?)",
                (doc.key, ord_, sec.heading),
            )
            self.conn.execute(
                "insert into sections_fts(rowid, title, heading, text) values (?,?,?,?)",
                (cur.lastrowid, doc.title, sec.heading, sec.text),
            )

    def reindex(self) -> int:
        """Rebuild the index from ``docs/`` from scratch, in one transaction.

        A full rebuild (not a hash-skipping sync), so a change to the splitter, tokenizer or
        schema always reaches the index. Unreadable files are collected in :attr:`errors` and
        two files carrying one key in :attr:`duplicates` (the later path wins); neither stops
        the run, and nothing on disk is deleted.
        """
        self.duplicates: list[tuple[str, Path, Path]] = []
        self.errors: list[tuple[Path, str]] = []
        docs: dict[str, tuple[Document, Path]] = {}
        for p in iter_doc_paths(self.root):
            try:
                doc = read_doc(p)
            except (ValueError, KeyError, TypeError, OSError) as e:
                self.errors.append((p, f"{type(e).__name__}: {e}"))
                continue
            if doc.key in docs:
                self.duplicates.append((doc.key, docs[doc.key][1], p))
            docs[doc.key] = (doc, p)
        with self.conn:
            # Drop and recreate (not just delete rows) so a schema or tokenizer change in
            # _SCHEMA reaches an existing index.
            self.conn.execute("drop table if exists sections_fts")
            self.conn.execute("drop table if exists sections")
            self.conn.execute("drop table if exists documents")
            self.conn.executescript(_SCHEMA)
            for doc, p in docs.values():
                self._insert(doc, p)
        return len(docs)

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
        per_doc: int | None = 1,
    ) -> list[Hit]:
        """Best sections first. ``per_doc`` caps sections per document (default: the best one
        only, so one long post cannot fill the page); ``None`` returns every section."""
        where = ["sections_fts match ?"]
        params: list[object] = []
        if source:
            where.append("d.source = ?")
            params.append(source)
        if after:
            where.append("d.published >= ?")
            params.append(after)
        if before:
            where.append("d.published != '' and d.published < ?")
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
        fetch = limit if per_doc is None else limit * 10
        try:
            rows = self.conn.execute(sql, [match, *params, fetch]).fetchall()
        except sqlite3.OperationalError as e:
            if any(w in str(e) for w in ("locked", "busy", "no such table", "disk")):
                raise  # an operational failure, not a query-syntax problem
            # Broken FTS syntax (an unbalanced quote): fall back to plain words.
            plain = " OR ".join(f'"{t}"' for t in re.findall(r"\w+", query))
            if not plain:
                return []
            rows = self.conn.execute(sql, [plain, *params, fetch]).fetchall()
        hits: list[Hit] = []
        per: dict[str, int] = {}
        for r in rows:
            if per_doc is not None and per.get(r["key"], 0) >= per_doc:
                continue
            per[r["key"]] = per.get(r["key"], 0) + 1
            hits.append(Hit(r["key"], r["source"], r["published"], r["title"], r["heading"],
                            r["url"], r["audience"], r["snip"], r["score"]))
            if len(hits) >= limit:
                break
        return hits
