"""Substack publications: sitemap -> per-post API -> raw JSON + markdown document.

Why this shape (see the design doc, "Why this exists"):

- ``/sitemap.xml`` lists every ``/p/<slug>`` the publication has ever published, so it is the
  list of what *should* exist. Reconciling against it is what turns "the archive looks fresh"
  into "the archive is missing 14 posts between June and September".
- ``/api/v1/posts/<slug>`` returns full ``body_html`` for free posts, and ``audience`` with an
  empty body for paid ones (recorded as paywalled, not missing).
- Do not use: the per-publication ``/api/v1/post/search`` (returns ``[]``), global
  ``substack.com/api/v1/top/search`` (SEO noise), or ``/api/v1/archive`` with ``offset``
  (rejected; it is cursor-paged via ``nextCursor`` and rejects ``limit=50``).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

from bs4 import BeautifulSoup
from markdownify import markdownify

from reading_archive.archive import save
from reading_archive.index import Index
from reading_archive.model import Document

USER_AGENT = "reading-archive/0.1 (personal archive; +https://github.com/johnnymo87)"
REQUEST_INTERVAL_S = 1.0
MAX_ATTEMPTS = 3
RATE_LIMIT_BACKOFF_S = (30.0, 120.0)


@dataclass(frozen=True)
class SubstackSource:
    name: str
    base_url: str  # scheme + host, no trailing slash


SOURCES: tuple[SubstackSource, ...] = (
    SubstackSource("zvi", "https://thezvi.substack.com"),
    SubstackSource("acx", "https://www.astralcodexten.com"),
)


@dataclass(frozen=True)
class FetchResult:
    status: int
    text: str | None


Http = Callable[[str], FetchResult]


def default_http() -> Http:
    import httpx

    client = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30.0,
                          follow_redirects=True)

    def get(url: str) -> FetchResult:
        try:
            r = client.get(url)
        except httpx.HTTPError as e:
            return FetchResult(0, f"{type(e).__name__}: {e}")
        return FetchResult(r.status_code, r.text if r.status_code == 200 else None)

    return get


# -- parsing ------------------------------------------------------------------------------

_SLUG = re.compile(r"/p/([^/?#]+)/?$")


def parse_sitemap(xml: str) -> list[str]:
    root = ElementTree.fromstring(xml)
    slugs: list[str] = []
    for loc in root.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc"):
        m = _SLUG.search((loc.text or "").strip())
        if m and m.group(1) not in slugs:
            slugs.append(m.group(1))
    return slugs


_CHROME_CLASSES = (
    "subscription-widget-wrap", "subscribe-widget", "button-wrapper", "share-dialog",
    "captioned-button-wrap", "footnote-anchor", "image-link-expand", "post-ufi",
)


def html_to_markdown(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for cls in _CHROME_CLASSES:
        for el in soup.select(f".{cls}"):
            el.decompose()
    for el in soup.find_all(["img", "svg", "script", "style", "source", "picture"]):
        el.decompose()
    md = markdownify(str(soup), heading_style="ATX", bullets="-")
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip() + "\n"


def post_to_document(src: SubstackSource, post: dict) -> Document:
    body_html = post.get("body_html") or ""
    body = html_to_markdown(body_html) if body_html.strip() else ""
    subtitle = (post.get("subtitle") or "").strip()
    if body and subtitle:
        body = f"*{subtitle}*\n\n{body}"
    bylines = post.get("publishedBylines") or []
    return Document(
        key=f"substack:{post['publication_id']}:{post['id']}",
        source=src.name,
        url=post.get("canonical_url") or f"{src.base_url}/p/{post['slug']}",
        title=post.get("title") or post["slug"],
        author=", ".join(b.get("name", "") for b in bylines if b.get("name")),
        published=(post.get("post_date") or "")[:10],
        audience=post.get("audience") or "unknown",
        origin="substack-api",
        fetched_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        body=body,
    )


# -- state --------------------------------------------------------------------------------

_STATE_SCHEMA = """
create table if not exists substack_fetch (
  source text not null, slug text not null,
  status text not null,              -- ok | paywalled | gone | error
  attempts integer not null default 0,
  last_error text, post_key text, updated_at text not null,
  primary key (source, slug)
);
create table if not exists sitemap_runs (
  source text not null, fetched_at text not null, count integer not null
);
"""


def _state(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(root / "state.sqlite3")
    conn.executescript(_STATE_SCHEMA)
    return conn


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _record(conn: sqlite3.Connection, src: str, slug: str, status: str, *,
            error: str | None = None, key: str | None = None) -> None:
    with conn:
        conn.execute(
            """insert into substack_fetch(source, slug, status, attempts, last_error, post_key,
                                          updated_at)
               values (?,?,?,1,?,?,?)
               on conflict(source, slug) do update set status=excluded.status,
                 attempts=attempts+1, last_error=excluded.last_error,
                 post_key=coalesce(excluded.post_key, post_key), updated_at=excluded.updated_at""",
            (src, slug, status, error, key, _now()),
        )


# -- sync ---------------------------------------------------------------------------------


@dataclass
class SyncReport:
    source: str
    sitemap_count: int = 0
    fetched: int = 0
    changed: int = 0
    paywalled: int = 0
    gone: int = 0
    errors: int = 0
    rate_limited: bool = False


def _todo(conn: sqlite3.Connection, src: str, slugs: list[str]) -> list[str]:
    done = {
        slug for slug, status, attempts in conn.execute(
            "select slug, status, attempts from substack_fetch where source=?", (src,))
        if status in ("ok", "paywalled", "gone") or attempts >= MAX_ATTEMPTS
    }
    return [s for s in slugs if s not in done]


def sync_source(
    root: Path,
    idx: Index,
    src: SubstackSource,
    *,
    http: Http | None = None,
    sleep: Callable[[float], None] = time.sleep,
    limit: int | None = None,
    log: Callable[[str], None] = lambda s: None,
) -> SyncReport:
    http = http or default_http()
    conn = _state(root)
    report = SyncReport(src.name)
    sm = http(f"{src.base_url}/sitemap.xml")
    if sm.status != 200 or not sm.text:
        raise RuntimeError(f"{src.name}: sitemap fetch failed (HTTP {sm.status})")
    slugs = parse_sitemap(sm.text)
    report.sitemap_count = len(slugs)
    with conn:
        conn.execute("insert into sitemap_runs values (?,?,?)", (src.name, _now(), len(slugs)))

    raw_dir = root / "raw" / "substack" / src.name
    raw_dir.mkdir(parents=True, exist_ok=True)
    todo = _todo(conn, src.name, slugs)
    if limit is not None:
        todo = todo[:limit]
    for n, slug in enumerate(todo):
        if n:
            sleep(REQUEST_INTERVAL_S)
        res = http(f"{src.base_url}/api/v1/posts/{slug}")
        for backoff in RATE_LIMIT_BACKOFF_S:
            if res.status != 429:
                break
            log(f"{src.name}: 429 on {slug}; backing off {backoff:.0f}s")
            sleep(backoff)
            res = http(f"{src.base_url}/api/v1/posts/{slug}")
        if res.status == 429:
            report.rate_limited = True
            log(f"{src.name}: still rate limited; stopping this run")
            break
        if res.status == 404:
            _record(conn, src.name, slug, "gone", error="HTTP 404")
            report.gone += 1
            continue
        if res.status != 200 or not res.text:
            _record(conn, src.name, slug, "error", error=f"HTTP {res.status}: {res.text or ''}"[:300])
            report.errors += 1
            continue
        try:
            post = json.loads(res.text)
            doc = post_to_document(src, post)
        except (ValueError, KeyError, TypeError) as e:
            _record(conn, src.name, slug, "error", error=f"parse: {type(e).__name__}: {e}"[:300])
            report.errors += 1
            continue
        tmp = raw_dir / f"{post['id']}.json.tmp"
        tmp.write_text(res.text, encoding="utf-8")
        tmp.replace(raw_dir / f"{post['id']}.json")
        _, changed = save(idx, doc)
        paywalled = not doc.body
        _record(conn, src.name, slug, "paywalled" if paywalled else "ok", key=doc.key)
        report.fetched += 1
        report.changed += int(changed)
        report.paywalled += int(paywalled)
        if (n + 1) % 50 == 0:
            log(f"{src.name}: {n + 1}/{len(todo)} fetched")
    conn.close()
    return report


# -- reconciliation -----------------------------------------------------------------------


@dataclass
class Reconciliation:
    source: str
    expected: int = 0
    ok: int = 0
    paywalled: int = 0
    gone: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # in the last sitemap, not archived
    given_up: list[str] = field(default_factory=list)  # missing and out of attempts
    unattempted: int = 0  # sitemap slugs with no fetch record at all (e.g. after --limit)
    sitemap_counts: list[int] = field(default_factory=list)
    last_sitemap_at: str | None = None

    @property
    def shrank(self) -> bool:
        return len(self.sitemap_counts) >= 2 and self.sitemap_counts[-1] < self.sitemap_counts[-2]


def reconcile(root: Path, src: SubstackSource) -> Reconciliation:
    """Compare what the last sitemap promised with what is archived.

    The slug list itself is not stored, so "expected" is the set of slugs the state table has
    seen; a slug never attempted (e.g. a ``--limit`` run) also counts as missing.
    """
    conn = _state(root)
    rec = Reconciliation(src.name)
    runs = conn.execute(
        "select count, fetched_at from sitemap_runs where source=? order by rowid", (src.name,)
    ).fetchall()
    rec.sitemap_counts = [r[0] for r in runs]
    rec.last_sitemap_at = runs[-1][1] if runs else None
    rows = conn.execute(
        "select slug, status, attempts from substack_fetch where source=?", (src.name,)
    ).fetchall()
    conn.close()
    for slug, status, attempts in rows:
        if status == "ok":
            rec.ok += 1
        elif status == "paywalled":
            rec.paywalled += 1
        elif status == "gone":
            rec.gone.append(slug)
        else:
            rec.missing.append(slug)
            if attempts >= MAX_ATTEMPTS:
                rec.given_up.append(slug)
    seen = rec.ok + rec.paywalled + len(rec.gone) + len(rec.missing)
    rec.expected = rec.sitemap_counts[-1] if rec.sitemap_counts else seen
    rec.unattempted = max(0, rec.expected - seen)
    return rec
