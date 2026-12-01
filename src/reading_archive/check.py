"""``ra status --check``: the problems worth a Telegram alert, each reported once.

The scheduled job runs ``ra sync`` and then this, twice a day. Anything printed here becomes an
alert, so the rules are about *noise* as much as detection:

- **Condition problems** (a source has gone stale, its sync has not succeeded lately, its
  sitemap was never fetched) persist until fixed. They are reported when first seen and then
  again every ``REPEAT_DAYS`` while they last, so a forgotten one keeps nagging, slowly.
- **Event problems** (a slug given up after its retries, a slug dropped from a sitemap, a
  sitemap that shrank, a calendar gap that just closed) are reported once. Re-reporting a
  deleted post twice a day forever teaches the reader to ignore the channel.

A problem that clears is forgotten, so if it comes back it is new again. ``ra status`` always
shows everything, reported or not.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reading_archive.index import Index
from reading_archive.status import source_status

# Sources the archive is expected to hold. One that has no documents at all is a problem too.
EXPECTED_SOURCES = ("zvi", "acx", "yglesias", "levine")
# Days without a new document before a source counts as stale. Generous on purpose: Levine takes
# multi-week breaks and ACX/Zvi have quiet weeks; this is for "the feed silently died".
STALE_DAYS = {"zvi": 10, "acx": 14, "yglesias": 10, "levine": 21}
DEFAULT_STALE_DAYS = 14
SYNC_STALE_DAYS = 3
REPEAT_DAYS = 3
NEW_GAP_DAYS = 7  # a calendar gap is "new" if it closed within this many days

_SCHEMA = """
create table if not exists check_alerts (
  id text primary key, first_seen text not null, last_reported text not null
);
create table if not exists sync_runs (
  source text primary key, last_ok text not null
);
"""


@dataclass(frozen=True)
class Problem:
    id: str
    text: str
    repeats: bool  # condition (re-reported every REPEAT_DAYS) vs event (once)


def _state(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(root / "state.sqlite3", timeout=60)
    conn.executescript(_SCHEMA)
    return conn


def record_sync_ok(root: Path, source: str, *, now: datetime | None = None) -> None:
    """Called after a source's sync finished without errors."""
    ts = (now or datetime.now(UTC)).replace(microsecond=0).isoformat()
    conn = _state(root)
    with conn:
        conn.execute("insert into sync_runs values (?, ?) on conflict(source) do update set "
                     "last_ok=excluded.last_ok", (source, ts))
    conn.close()


def last_sync_ok(root: Path) -> dict[str, datetime]:
    conn = _state(root)
    rows = conn.execute("select source, last_ok from sync_runs").fetchall()
    conn.close()
    return {s: datetime.fromisoformat(t) for s, t in rows}


def find_problems(idx: Index, *, now: datetime) -> list[Problem]:
    from reading_archive.substack import SOURCES, reconcile

    today = now.date()
    out: list[Problem] = []
    for name in EXPECTED_SOURCES:
        st = source_status(idx, name, today=today)
        limit = STALE_DAYS.get(name, DEFAULT_STALE_DAYS)
        if st.documents == 0:
            out.append(Problem(f"empty:{name}", f"{name}: no documents at all", True))
        elif st.newest_age_days is not None and st.newest_age_days > limit:
            out.append(Problem(f"stale:{name}", f"{name}: newest document is {st.last}, "
                               f"{st.newest_age_days} days old (limit {limit})", True))
        for a, b in st.gaps:
            if (today - b).days <= NEW_GAP_DAYS:
                out.append(Problem(f"gap:{name}:{a}:{b}",
                                   f"{name}: nothing archived between {a} and {b}", False))

    for src in SOURCES:
        rec = reconcile(idx.root, src)
        if not rec.sitemap_counts:
            out.append(Problem(f"nositemap:{src.name}",
                               f"{src.name}: sitemap never fetched", True))
            continue
        for slug in rec.given_up:
            out.append(Problem(f"gaveup:{src.name}:{slug}",
                               f"{src.name}: gave up fetching {slug} after retries", False))
        for slug in rec.dropped:
            out.append(Problem(f"dropped:{src.name}:{slug}",
                               f"{src.name}: {slug} disappeared from the sitemap", False))
        if not rec.dropped and rec.shrank:
            out.append(Problem(
                f"shrank:{src.name}:{rec.last_sitemap_at}",
                f"{src.name}: sitemap shrank {rec.sitemap_counts[-2]} -> "
                f"{rec.sitemap_counts[-1]}", False))

    last = last_sync_ok(idx.root)
    for name in [s.name for s in SOURCES] + ["email"]:
        when = last.get(name)
        if when is None:
            out.append(Problem(f"nosync:{name}", f"{name}: no successful sync recorded", True))
        elif now - when > timedelta(days=SYNC_STALE_DAYS):
            out.append(Problem(f"syncstale:{name}", f"{name}: last successful sync "
                               f"{when.date()}, {(now - when).days} days ago", True))
    return out


def to_report(root: Path, problems: list[Problem], *, now: datetime) -> list[Problem]:
    """The subset of ``problems`` due for reporting now; records them as reported and forgets
    problems that have cleared."""
    ts = now.replace(microsecond=0).isoformat()
    conn = _state(root)
    seen = {i: datetime.fromisoformat(t) for i, t in
            conn.execute("select id, last_reported from check_alerts")}
    due = [p for p in problems if p.id not in seen or
           (p.repeats and now - seen[p.id] >= timedelta(days=REPEAT_DAYS))]
    current = {p.id for p in problems}
    with conn:
        conn.executemany("delete from check_alerts where id=?",
                         [(i,) for i in seen if i not in current])
        conn.executemany(
            "insert into check_alerts values (?, ?, ?) on conflict(id) do update set "
            "last_reported=excluded.last_reported", [(p.id, ts, ts) for p in due])
    conn.close()
    return due
