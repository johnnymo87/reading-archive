"""``ra status --check``: the problems worth an alert (pigeon), each reported once.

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

Checking never marks anything reported: the scheduled job acknowledges the ids (``ra status
--ack``) only after the alert was delivered, so a failed delivery, or someone running
``--check`` by hand, cannot swallow an alert.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reading_archive.index import Index
from reading_archive.status import source_status

# Sources the archive is expected to hold. One that has no documents at all is a problem too.
EXPECTED_SOURCES = ("zvi", "acx", "yglesias", "levine")
# What each clean-run marker means, for the "not clean for N days" text.
RUN_LABELS = {
    "email": "email: R2/inbox listing has not succeeded",
    "email-items": "email: some messages have failed to parse on every run",
    "backup": "backup: docs/ has not been pushed",
}
# Lines listed per aggregated problem before "…".
MAX_LISTED = 8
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
        # One problem per source and kind, its id the set of slugs: a truncated sitemap that
        # drops 1,300 slugs is one line, and a later change to the set is a new event.
        for kind, slugs, what in (("gaveup", rec.given_up, "gave up fetching after retries"),
                                  ("dropped", rec.dropped, "disappeared from the sitemap")):
            if slugs:
                listed = ", ".join(slugs[:MAX_LISTED]) + (" …" if len(slugs) > MAX_LISTED
                                                          else "")
                digest = hashlib.sha256("\n".join(sorted(slugs)).encode()).hexdigest()[:12]
                out.append(Problem(f"{kind}:{src.name}:{digest}",
                                   f"{src.name}: {len(slugs)} post(s) {what}: {listed}", False))

    last = last_sync_ok(idx.root)
    for name in [s.name for s in SOURCES] + list(RUN_LABELS):
        label = RUN_LABELS.get(name, f"{name}: sync has not finished cleanly")
        when = last.get(name)
        if when is None:
            out.append(Problem(f"nosync:{name}", f"{label} yet (no clean run recorded)", True))
        elif now - when > timedelta(days=SYNC_STALE_DAYS):
            out.append(Problem(f"syncstale:{name}", f"{label} for {(now - when).days} days "
                               f"(last clean {when.date()}; see the sync journal)", True))
    return out


def due(root: Path, problems: list[Problem], *, now: datetime) -> list[Problem]:
    """The subset of ``problems`` due for reporting now. Forgets problems that have cleared, but
    marks nothing as reported (see ``acknowledge``)."""
    conn = _state(root)
    seen = {i: datetime.fromisoformat(t) for i, t in
            conn.execute("select id, last_reported from check_alerts")}
    current = {p.id for p in problems}
    with conn:
        conn.executemany("delete from check_alerts where id=?",
                         [(i,) for i in seen if i not in current])
    conn.close()
    return [p for p in problems if p.id not in seen or
            (p.repeats and now - seen[p.id] >= timedelta(days=REPEAT_DAYS))]


def acknowledge(root: Path, ids: list[str], *, now: datetime) -> None:
    """Record ``ids`` as reported at ``now`` (call only after the alert was delivered)."""
    ts = now.replace(microsecond=0).isoformat()
    conn = _state(root)
    with conn:
        conn.executemany(
            "insert into check_alerts values (?, ?, ?) on conflict(id) do update set "
            "last_reported=excluded.last_reported", [(i, ts, ts) for i in ids])
    conn.close()
