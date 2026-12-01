"""``ra``: the reading-archive command line."""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from datetime import date

from reading_archive.config import ArchiveRootMissing, archive_root
from reading_archive.index import Index
from reading_archive.status import source_status, sources
from reading_archive.store import read_doc


def _iso(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from None


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ra", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="BM25-ranked section search")
    s.add_argument("query")
    s.add_argument("--source")
    s.add_argument("--after", type=_iso, help="published on/after YYYY-MM-DD")
    s.add_argument("--before", type=_iso, help="published before YYYY-MM-DD")
    s.add_argument("-n", type=int, default=10)
    s.add_argument("--json", action="store_true")

    sh = sub.add_parser("show", help="print a document by key or URL")
    sh.add_argument("key")

    st = sub.add_parser("status", help="per-source coverage and gaps")
    st.add_argument("--source")
    st.add_argument("--json", action="store_true")

    sub.add_parser("reindex", help="rebuild index.sqlite3 from docs/")

    sy = sub.add_parser("sync", help="fetch new documents from sources")
    sy.add_argument("--source", action="append", help="repeatable; default: all")
    sy.add_argument("--limit", type=int, help="max posts to fetch per source this run")
    sy.add_argument("--retry-failed", action="store_true",
                    help="reset the retry budget of slugs that failed before")
    return p


def _search(idx: Index, a: argparse.Namespace) -> int:
    hits = idx.search(a.query, source=a.source, after=a.after, before=a.before, limit=a.n)
    if a.json:
        print(json.dumps([h.to_dict() for h in hits], indent=2, ensure_ascii=False))
        return 0 if hits else 1
    if not hits:
        print("no hits (run `ra status` before trusting a miss)", file=sys.stderr)
        return 1
    for i, h in enumerate(hits, 1):
        where = f"{h.title} › {h.heading}" if h.heading else h.title
        paid = "" if h.audience in ("everyone", "unknown") else f" [{h.audience}]"
        print(f"{i:>2}. {h.published or '????-??-??'}  {h.source}{paid}  {where}")
        print(f"    {h.url}")
        print(textwrap.indent(textwrap.fill(h.snippet.replace("\n", " "), 100), "    "))
        print(f"    key={h.key}")
    return 0


def _show(idx: Index, a: argparse.Namespace) -> int:
    row = idx.get(a.key)
    if row is None or not row["path"]:
        print(f"not found: {a.key}", file=sys.stderr)
        return 1
    doc = read_doc(idx.root / row["path"])
    print(f"# {doc.title}\n\n{doc.published}  {doc.source}  {doc.url}\n")
    print(doc.body)
    return 0


def _status(idx: Index, a: argparse.Namespace) -> int:
    today = date.today()
    names = [a.source] if a.source else sources(idx)
    stats = [source_status(idx, n, today=today) for n in names]
    if a.json:
        print(json.dumps([s.__dict__ for s in stats], default=str, indent=2))
        return 0
    if not stats:
        print("archive is empty")
    for s in stats:
        print(f"{s.source}: {s.documents} docs ({s.paywalled} paywalled), "
              f"{s.first} → {s.last}, newest {s.newest_age_days}d old")
        for a_, b in s.gaps:
            print(f"  GAP: nothing between {a_} and {b} ({(b - a_).days} days)")
        for note in s.notes:
            print(f"  {note}")
    return 0


def _sync(idx: Index, a: argparse.Namespace) -> int:
    from reading_archive import substack

    wanted = set(a.source or [])
    known = {s.name for s in substack.SOURCES}
    if wanted - known:
        print(f"unknown source(s): {sorted(wanted - known)}; known: {sorted(known)}",
              file=sys.stderr)
        return 2
    try:
        with substack.sync_lock(idx.root):
            return _sync_locked(idx, a, wanted)
    except substack.SyncLocked as e:
        print(f"ra sync: {e}; not starting a second one", file=sys.stderr)
        return 0


def _sync_locked(idx: Index, a: argparse.Namespace, wanted: set[str]) -> int:
    from reading_archive import substack

    rc = 0
    for src in substack.SOURCES:
        if wanted and src.name not in wanted:
            continue
        if a.retry_failed:
            print(f"{src.name}: reset {substack.retry_failed(idx.root, src)} failed slugs")
        try:
            r = substack.sync_source(idx.root, idx, src, limit=a.limit,
                                     log=lambda m: print(m, file=sys.stderr, flush=True))
        except RuntimeError as e:
            print(f"{src.name}: FAILED: {e}", file=sys.stderr)
            rc = 1
            continue
        print(f"{src.name}: sitemap {r.sitemap_count}, fetched {r.fetched} "
              f"({r.changed} changed, {r.paywalled} paywalled), {r.gone} gone, "
              f"{r.errors} errors{', STOPPED EARLY (blocked)' if r.rate_limited else ''}")
        if r.errors or r.rate_limited:
            rc = 1
    return rc


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    try:
        root = archive_root()
    except ArchiveRootMissing as e:
        print(f"ra: {e}", file=sys.stderr)
        return 2
    idx = Index.open(root)
    try:
        if a.cmd == "search":
            return _search(idx, a)
        if a.cmd == "show":
            return _show(idx, a)
        if a.cmd == "status":
            return _status(idx, a)
        if a.cmd == "sync":
            return _sync(idx, a)
        if a.cmd == "reindex":
            n = idx.reindex()
            print(f"indexed {n} documents")
            for key, a_, b in idx.duplicates:
                print(f"DUPLICATE key {key}: {a_} and {b}", file=sys.stderr)
            for path, err in idx.errors:
                print(f"UNREADABLE {path}: {err}", file=sys.stderr)
            return 1 if idx.duplicates or idx.errors else 0
    finally:
        idx.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
