"""Coverage reporting: what each source holds, and where it has holes.

The calendar heuristic here (a run of days longer than ``max(3 x median interval, 14 days)`` with
no documents) is the fallback for sources with no list of what *should* exist. Sources that have
one (Substack sitemaps) add an expected-but-missing reconciliation on top (T2).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date

from reading_archive.index import Index

GAP_FLOOR_DAYS = 14
GAP_MEDIAN_FACTOR = 3


def find_gaps(days: list[date]) -> list[tuple[date, date]]:
    """Return ``(last_before, first_after)`` pairs bracketing suspicious empty stretches."""
    uniq = sorted(set(days))
    if len(uniq) < 2:
        return []
    deltas = [(b - a).days for a, b in zip(uniq, uniq[1:], strict=False)]
    threshold = max(GAP_FLOOR_DAYS, GAP_MEDIAN_FACTOR * statistics.median(deltas))
    return [(a, b) for a, b, d in zip(uniq, uniq[1:], deltas, strict=False) if d > threshold]


@dataclass
class SourceStatus:
    source: str
    documents: int
    paywalled: int
    first: date | None
    last: date | None
    newest_age_days: int | None
    gaps: list[tuple[date, date]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _d(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def sources(idx: Index) -> list[str]:
    return [r[0] for r in idx.conn.execute("select distinct source from documents order by 1")]


def _has_sitemap(source: str) -> bool:
    from reading_archive.substack import SOURCES

    return any(s.name == source for s in SOURCES)


def _substack_notes(idx: Index, source: str) -> list[str]:
    from reading_archive.substack import SOURCES, reconcile

    src = next((s for s in SOURCES if s.name == source), None)
    if src is None:
        return []
    rec = reconcile(idx.root, src)
    if not rec.sitemap_counts:
        return ["sitemap never fetched: run `ra sync`"]
    not_kept = ""
    if src.paid_since:
        import sqlite3

        conn = sqlite3.connect(idx.root / "state.sqlite3", timeout=60)
        keys = [r[0] for r in conn.execute(
            "select post_key from substack_fetch where source=? and status='paywalled' "
            "and post_key is not null", (source,))]
        conn.close()
        have = {r[0] for r in idx.conn.execute(
            "select key from documents where source=?", (source,))}
        n = sum(1 for k in keys if k not in have)
        if n:
            not_kept = f" ({n} published before {src.paid_since}, not kept)"
    notes = [f"sitemap {rec.expected} (as of {rec.last_sitemap_at}): {rec.ok} archived, "
             f"{rec.paywalled} paywalled{not_kept}, {len(rec.gone)} gone, "
             f"{len(rec.missing)} failing, {rec.unattempted} not yet fetched"]
    if rec.missing:
        notes.append("MISSING: " + ", ".join(rec.missing[:8]) + (" …" if len(rec.missing) > 8 else ""))
    if rec.given_up:
        notes.append(f"GAVE UP after retries: {', '.join(rec.given_up[:8])}")
    if rec.dropped:
        notes.append(f"DROPPED from sitemap: {', '.join(rec.dropped[:8])}")
    elif rec.shrank:
        notes.append(f"SITEMAP SHRANK: {rec.sitemap_counts[-2]} -> {rec.sitemap_counts[-1]}")
    return notes


def source_status(idx: Index, source: str, *, today: date) -> SourceStatus:
    rows = idx.conn.execute(
        "select published, audience, (select count(*) from sections s where s.doc_key = key) "
        "from documents where source=?",
        (source,),
    ).fetchall()
    days = [d for d in (_d(r[0]) for r in rows) if d]
    paywalled = sum(1 for r in rows if r[1] not in ("everyone", "unknown") and r[2] == 0)
    first = min(days) if days else None
    last = max(days) if days else None
    return SourceStatus(
        source=source,
        documents=len(rows),
        paywalled=paywalled,
        first=first,
        last=last,
        newest_age_days=(today - last).days if last else None,
        # Sources with a sitemap are reconciled against it; the calendar heuristic is only for
        # sources without a list of what should exist (it false-alarms on irregular posting).
        gaps=[] if _has_sitemap(source) else find_gaps(days),
        notes=_substack_notes(idx, source),
    )
