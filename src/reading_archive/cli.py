"""``ra``: the reading-archive command line."""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from datetime import date
from pathlib import Path

from reading_archive.check import record_sync_ok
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
    s.add_argument("--all-sections", action="store_true",
                   help="list every matching section (default: best section per document)")

    sh = sub.add_parser("show", help="print a document by key or URL")
    sh.add_argument("key")

    st = sub.add_parser("status", help="per-source coverage and gaps")
    st.add_argument("--source")
    st.add_argument("--json", action="store_true")
    st.add_argument("--check", action="store_true",
                    help="print only problems due for an alert (new, or a still-open condition "
                    "last reported 3+ days ago) and exit 1 if there are any; with --json, "
                    "[{id, text}]. Marks nothing as reported")
    st.add_argument("--ack", nargs="+", metavar="ID",
                    help="record problem ids as reported (after the alert was delivered)")

    b = sub.add_parser("backup", help="commit docs/ and push it to its git remote")
    b.add_argument("--no-push", action="store_true")

    sub.add_parser("reindex", help="rebuild index.sqlite3 from docs/")
    sub.add_parser("rederive", help="re-derive Substack docs from raw API JSON (after a "
                   "parser change; no network)")

    sy = sub.add_parser("sync", help="fetch new documents from sources")
    sy.add_argument("--source", action="append", help="repeatable; default: all")
    sy.add_argument("--limit", type=int, help="max posts to fetch per source this run")
    sy.add_argument("--retry-failed", action="store_true",
                    help="reset the retry budget of slugs that failed before")
    sy.add_argument("--reprocess-email", action="store_true",
                    help="re-parse every email, not only new ones (after a parser change)")
    return p


def _search(idx: Index, a: argparse.Namespace) -> int:
    hits = idx.search(a.query, source=a.source, after=a.after, before=a.before, limit=a.n,
                      per_doc=None if a.all_sections else 1)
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


def _check(idx: Index, *, json_out: bool) -> int:
    from datetime import UTC, datetime

    from reading_archive.check import due, find_problems

    now = datetime.now(UTC)
    problems = find_problems(idx, now=now)
    todo = due(idx.root, problems, now=now)
    if json_out:
        print(json.dumps([{"id": p.id, "text": p.text} for p in todo]))
    else:
        for p in todo:
            print(p.text)
    quiet = len(problems) - len(todo)
    if quiet:
        print(f"({quiet} known problem(s) not re-reported; see `ra status`)", file=sys.stderr)
    return 1 if todo else 0


def _status(idx: Index, a: argparse.Namespace) -> int:
    if a.ack:
        from datetime import UTC, datetime

        from reading_archive.check import acknowledge

        acknowledge(idx.root, a.ack, now=datetime.now(UTC))
        return 0
    if a.check:
        return _check(idx, json_out=a.json)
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
    known = {s.name for s in substack.SOURCES} | {"email"}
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
        else:
            record_sync_ok(idx.root, src.name)
    if not wanted or "email" in wanted:
        rc = max(rc, _sync_email(idx, a))
    return rc


def _sync_email(idx: Index, a: argparse.Namespace) -> int:
    from reading_archive import emails
    from reading_archive.config import r2_credentials

    rc = 0
    log = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731
    origins: list[tuple[str, object]] = [("local", emails.local_items(idx.root))]
    creds = r2_credentials(idx.root)
    if creds is None:
        print("email/r2: SKIPPED: read-only R2 credentials unavailable", file=sys.stderr)
        rc = 1
    else:
        import boto3

        client = boto3.client(
            "s3", endpoint_url=f"https://{creds['account_id']}.r2.cloudflarestorage.com",
            aws_access_key_id=creds["access_key_id"],
            aws_secret_access_key=creds["secret_access_key"], region_name="auto")
        origins.append(("r2", emails.r2_items(client)))
    listing_ok = creds is not None
    item_errors = 0
    for origin, items in origins:
        try:
            r = emails.ingest(idx.root, idx, origin, items, log=log,  # type: ignore[arg-type]
                              reprocess=a.reprocess_email)
        except Exception as e:  # listing failure etc.
            print(f"email/{origin}: FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            rc = 1
            listing_ok = False
            continue
        skipped = ", ".join(f"{k}: {v}" for k, v in sorted(r.skipped.items()))
        print(f"email/{origin}: {r.seen} new, {r.archived} archived, {r.unchanged} unchanged, "
              f"{r.errors} errors{'; skipped ' + skipped if skipped else ''}")
        if r.errors:
            rc = 1
            item_errors += r.errors
    if listing_ok:
        record_sync_ok(idx.root, "email")
        if not item_errors:
            record_sync_ok(idx.root, "email-items")
    return rc


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    try:
        root = archive_root()
    except ArchiveRootMissing as e:
        print(f"ra: {e}", file=sys.stderr)
        return 2
    try:
        return _run(a, root)
    except Exception:  # exit 1 means "ran, found problems"; a crash must be distinguishable
        import traceback

        traceback.print_exc()
        return 3


def _run(a: argparse.Namespace, root: Path) -> int:
    idx = Index.open(root)
    try:
        if a.cmd == "search":
            return _search(idx, a)
        if a.cmd == "show":
            return _show(idx, a)
        if a.cmd == "status":
            return _status(idx, a)
        if a.cmd == "rederive":
            from reading_archive import substack

            for src in substack.SOURCES:
                seen, changed = substack.rederive(idx.root, idx, src)
                print(f"{src.name}: {seen} raw posts, {changed} documents changed")
            return 0
        if a.cmd == "sync":
            return _sync(idx, a)
        if a.cmd == "backup":
            from reading_archive.backup import backup

            rc = backup(idx.root, push=not a.no_push)
            if rc == 0 and not a.no_push:
                record_sync_ok(idx.root, "backup")
            return rc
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
