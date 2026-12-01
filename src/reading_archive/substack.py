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

import contextlib
import fcntl
import json
import os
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
# Consecutive transient failures (5xx, 403, network) before a run stops *without* charging the
# remaining slugs an attempt: an outage must not exhaust every slug's retry budget.
CIRCUIT_BREAKER = 5


@dataclass(frozen=True)
class SubstackSource:
    name: str
    base_url: str  # scheme + host, no trailing slash
    # Paid posts published before this date (YYYY-MM-DD) are not kept at all: no paid email
    # can ever fill them, and a title-only record is noise. Their fetch state stays
    # ``paywalled``, so sync never refetches them and reconciliation counts them as expected.
    paid_since: str | None = None


SOURCES: tuple[SubstackSource, ...] = (
    SubstackSource("zvi", "https://thezvi.substack.com"),
    SubstackSource("acx", "https://www.astralcodexten.com"),
    # Slow Boring: free posts from the API; paid ones are filled from email (emails.py).
    # Jonathan's paid subscription started 2026-02-19 (receipt in Gmail); before it he got
    # only previews, and he chose not to keep pre-subscription paid posts (bead ad4.18).
    SubstackSource("yglesias", "https://www.slowboring.com", paid_since="2026-02-19"),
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


_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def parse_sitemap_entries(xml: str) -> dict[str, str]:
    """``slug -> lastmod`` (``""`` when absent), in sitemap order. Raises ``ValueError`` on
    something that is not a sitemap (e.g. an HTML challenge page served with 200)."""
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as e:
        raise ValueError(f"not a sitemap: {e}") from None
    out: dict[str, str] = {}
    for url in root.iter(f"{_NS}url"):
        m = _SLUG.search((url.findtext(f"{_NS}loc") or "").strip())
        if m and m.group(1) not in out:
            out[m.group(1)] = (url.findtext(f"{_NS}lastmod") or "").strip()
    return out


def parse_sitemap(xml: str) -> list[str]:
    return list(parse_sitemap_entries(xml))


_CHROME_CLASSES = (
    "subscription-widget-wrap", "subscribe-widget", "button-wrapper", "share-dialog",
    "captioned-button-wrap", "image-link-expand", "post-ufi",
)


_TABLE_LINE = re.compile(r"\s*\|.*\|\s*")
_EMPTY_ROW = re.compile(r"\s*\|[\s|:-]*\|\s*")


def _drop_empty_tables(md: str) -> str:
    """Email layout tables convert to tables of empty cells; drop a table only if *every*
    row is empty (a real table keeps its ``| --- |`` separator)."""
    out: list[str] = []
    block: list[str] = []
    for line in md.split("\n") + [""]:
        if _TABLE_LINE.fullmatch(line):
            block.append(line)
            continue
        if block and not all(_EMPTY_ROW.fullmatch(b) for b in block):
            out += block
        block = []
        out.append(line)
    return "\n".join(out[:-1])


def html_to_markdown(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for cls in _CHROME_CLASSES:
        for el in soup.select(f".{cls}"):
            el.decompose()
    for el in soup.find_all(["img", "svg", "script", "style", "source", "picture"]):
        el.decompose()
    # Footnotes: inline anchor -> [^N]; footnote body -> "[^N]: text" (ACX uses many).
    for a in soup.select("a.footnote-anchor"):
        a.replace_with(f"[^{a.get_text(strip=True)}]")
    for fn in soup.select("div.footnote"):
        num = fn.select_one("a.footnote-number")
        label = num.get_text(strip=True) if num else "?"
        if num:
            num.decompose()
        content = fn.select_one(".footnote-content") or fn
        fn.replace_with(soup.new_string(f"\n\n[^{label}]: {content.get_text(' ', strip=True)}\n\n"))
    # Embeds (YouTube, Polymarket, tweets...) would otherwise vanish without a trace.
    for el in soup.select("[data-component-name$='ToDOM']"):
        attrs = el.get("data-attrs") or ""
        m = re.search(r'"(?:url|src|href)"\s*:\s*"([^"]+)"', attrs)
        name = el["data-component-name"].removesuffix("ToDOM")
        if not el.get_text(strip=True):
            el.replace_with(f"[embed: {name}{' ' + m.group(1) if m else ''}]")
    md = markdownify(str(soup), heading_style="ATX", bullets="-", escape_underscores=False,
                     escape_asterisks=False, sup_symbol="^")
    md = _drop_empty_tables(md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip() + "\n"


def is_preview(post: dict) -> bool:
    """A non-public post the API answered with a teaser rather than the post.

    Paid ACX posts come back with an empty ``body_html``, but Slow Boring's come back with a
    ~5 KB truncated body and no paywall marker (verified on make-housing-affordable-again:
    5,472 chars of a 1,693-word post). Treating that as the post would archive a stub and
    shut out the full-text email copy.
    """
    if (post.get("audience") or "everyone") == "everyone":
        return False
    if post.get("truncated_body_text"):
        return True
    words = len(BeautifulSoup(post.get("body_html") or "", "html.parser").get_text().split())
    wc = post.get("wordcount") or 0
    return not words or (wc and words < 0.8 * wc)


def post_to_document(src: SubstackSource, post: dict) -> Document:
    body_html = "" if is_preview(post) else (post.get("body_html") or "")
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
-- The slug *set* of each source's latest sitemap, so reconciliation is set-based: a rename plus
-- an addition cannot hide a missing post the way a count comparison can.
create table if not exists sitemap_slugs (
  source text not null, slug text not null, lastmod text not null default '',
  listed integer not null,          -- 1 = in the latest sitemap, 0 = dropped from it
  first_seen text not null, last_seen text not null,
  primary key (source, slug)
);
"""


def _state(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(root / "state.sqlite3", timeout=60)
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


class SyncLocked(RuntimeError):
    pass


@contextlib.contextmanager
def sync_lock(root: Path):
    """One ``ra sync`` at a time per archive (a timer firing mid-backfill would double the
    request rate and race on tmp files)."""
    fh = (root / ".sync.lock").open("w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise SyncLocked("another `ra sync` is running") from None
    try:
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def _store_sitemap(conn: sqlite3.Connection, src: str, entries: dict[str, str]) -> None:
    now = _now()
    with conn:
        conn.execute("insert into sitemap_runs values (?,?,?)", (src, now, len(entries)))
        conn.execute("update sitemap_slugs set listed=0 where source=?", (src,))
        conn.executemany(
            """insert into sitemap_slugs(source, slug, lastmod, listed, first_seen, last_seen)
               values (?,?,?,1,?,?)
               on conflict(source, slug) do update set lastmod=excluded.lastmod, listed=1,
                 last_seen=excluded.last_seen""",
            [(src, slug, lm, now, now) for slug, lm in entries.items()],
        )


def _has_email_body(idx: Index, key: str) -> bool:
    path = idx.path_for(key)
    if path is None or not path.exists():
        return False
    from reading_archive.store import read_doc

    try:
        d = read_doc(path)
    except (ValueError, KeyError, TypeError, OSError):
        return False
    return d.origin == "email" and bool(d.body.strip())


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
    try:
        entries = parse_sitemap_entries(sm.text)
    except ValueError as e:
        raise RuntimeError(f"{src.name}: sitemap unparseable: {e}") from None
    if not entries:
        raise RuntimeError(f"{src.name}: sitemap lists no posts")
    slugs = list(entries)
    report.sitemap_count = len(slugs)
    _store_sitemap(conn, src.name, entries)

    raw_dir = root / "raw" / "substack" / src.name
    raw_dir.mkdir(parents=True, exist_ok=True)
    todo = _todo(conn, src.name, slugs)
    if limit is not None:
        todo = todo[:limit]
    transient_streak = 0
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
            transient_streak = 0
            continue
        if res.status != 200 or not res.text:
            transient_streak += 1
            if transient_streak >= CIRCUIT_BREAKER:
                report.errors += 1
                report.rate_limited = True  # treat like a block: stop, charge nothing more
                log(f"{src.name}: {transient_streak} consecutive failures "
                    f"(last HTTP {res.status}); stopping this run")
                break
            _record(conn, src.name, slug, "error", error=f"HTTP {res.status}: {res.text or ''}"[:300])
            report.errors += 1
            sleep(REQUEST_INTERVAL_S * 2**transient_streak)
            continue
        transient_streak = 0
        try:
            post = json.loads(res.text)
            doc = post_to_document(src, post)
        except (ValueError, KeyError, TypeError) as e:
            _record(conn, src.name, slug, "error", error=f"parse: {type(e).__name__}: {e}"[:300])
            report.errors += 1
            continue
        tmp = raw_dir / f"{post['id']}.json.tmp.{os.getpid()}"
        tmp.write_text(res.text, encoding="utf-8")
        tmp.replace(raw_dir / f"{post['id']}.json")
        paywalled = not doc.body
        changed = _save_api_doc(idx, doc, src)
        _record(conn, src.name, slug, "paywalled" if paywalled else "ok", key=doc.key)
        report.fetched += 1
        report.changed += int(changed)
        report.paywalled += int(paywalled)
        if (n + 1) % 50 == 0:
            log(f"{src.name}: {n + 1}/{len(todo)} fetched")
    conn.close()
    return report


def _before_paid_since(src: SubstackSource, doc: Document) -> bool:
    return (src.paid_since is not None and not doc.body
            and doc.audience in ("only_paid", "founding")
            and bool(doc.published) and doc.published < src.paid_since)


def _save_api_doc(idx: Index, doc: Document, src: SubstackSource) -> bool:
    if not doc.body and _has_email_body(idx, doc.key):
        # The paid text already arrived another way (email): the API's empty/teaser answer
        # must never overwrite it.
        return False
    if _before_paid_since(src, doc):
        # Not kept; drop a title-only record an earlier run (or rederive) wrote.
        path = idx.path_for(doc.key)
        if path is None:
            return False
        idx.delete(doc.key)
        path.unlink(missing_ok=True)
        return True
    return save(idx, doc)[1]


def rederive(root: Path, idx: Index, src: SubstackSource) -> tuple[int, int]:
    """Re-derive every document of ``src`` from its stored raw API JSON (the truth) with the
    current parser. Returns ``(seen, changed)``. No network."""
    conn = _state(root)
    seen = changed = 0
    for p in sorted((root / "raw" / "substack" / src.name).glob("*.json")):
        post = json.loads(p.read_text(encoding="utf-8"))
        doc = post_to_document(src, post)
        seen += 1
        changed += int(_save_api_doc(idx, doc, src))
        with conn:
            conn.execute("update substack_fetch set status=? where source=? and slug=?",
                         ("paywalled" if not doc.body else "ok", src.name, post.get("slug")))
    conn.close()
    return seen, changed


def retry_failed(root: Path, src: SubstackSource) -> int:
    """Give every ``error`` slug a fresh retry budget. Returns how many were reset."""
    conn = _state(root)
    with conn:
        n = conn.execute(
            "update substack_fetch set attempts=0 where source=? and status='error'", (src.name,)
        ).rowcount
    conn.close()
    return n


# -- reconciliation -----------------------------------------------------------------------


@dataclass
class Reconciliation:
    source: str
    expected: int = 0  # slugs in the latest sitemap
    ok: int = 0
    paywalled: int = 0
    gone: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # listed now, not archived (any reason)
    given_up: list[str] = field(default_factory=list)  # missing and out of attempts
    unattempted: int = 0  # listed now, never fetched (e.g. after --limit)
    dropped: list[str] = field(default_factory=list)  # listed before, not in the latest sitemap
    sitemap_counts: list[int] = field(default_factory=list)
    last_sitemap_at: str | None = None

    @property
    def shrank(self) -> bool:
        return bool(self.dropped) or (
            len(self.sitemap_counts) >= 2 and self.sitemap_counts[-1] < self.sitemap_counts[-2]
        )


def reconcile(root: Path, src: SubstackSource) -> Reconciliation:
    """Set-based: the latest sitemap's slugs versus fetch outcomes."""
    conn = _state(root)
    rec = Reconciliation(src.name)
    runs = conn.execute(
        "select count, fetched_at from sitemap_runs where source=? order by rowid", (src.name,)
    ).fetchall()
    rec.sitemap_counts = [r[0] for r in runs]
    rec.last_sitemap_at = runs[-1][1] if runs else None
    rows = conn.execute(
        """select s.slug, s.listed, f.status, coalesce(f.attempts, 0)
           from sitemap_slugs s left join substack_fetch f
             on f.source = s.source and f.slug = s.slug
           where s.source = ? order by s.first_seen, s.slug""",
        (src.name,),
    ).fetchall()
    conn.close()
    for slug, listed, status, attempts in rows:
        if not listed:
            rec.dropped.append(slug)
            continue
        rec.expected += 1
        if status == "ok":
            rec.ok += 1
        elif status == "paywalled":
            rec.paywalled += 1
        elif status == "gone":
            rec.gone.append(slug)
        elif status is None:
            rec.unattempted += 1
        else:
            rec.missing.append(slug)
            if attempts >= MAX_ATTEMPTS:
                rec.given_up.append(slug)
    return rec
