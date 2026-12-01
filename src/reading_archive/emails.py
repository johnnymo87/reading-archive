"""Newsletter emails -> documents.

Sources of raw ``.eml``:

- my-podcasts' R2 bucket, ``inbox/raw/<uuid>.eml`` (read-only token). Each object carries the
  ingest worker's ``route_tag`` metadata; that is the classifier, so this module never
  disagrees with the pipeline about what an email is.
- a local drop dir, ``<root>/inbox-eml/`` (emails downloaded from Gmail), classified from
  the email itself (Substack's ``X-Mailgun-Variables`` / the sender).

Every processed email is copied to ``raw/email/<source>/`` (the truth) and recorded in
``state.sqlite3`` so it is processed once.

Substack emails are keyed ``substack:<publication_id>:<post_id>``, the same key the API
adapter uses, so the email copy of a paid post fills the API's empty paywalled document. An
email never overwrites a document that already has a body, and a truncated free-tier preview
(an HTML ``data-component-name="Paywall"`` block) is never archived as if it were the post.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from reading_archive.archive import save
from reading_archive.index import Index
from reading_archive.model import Document
from reading_archive.store import read_doc
from reading_archive.substack import html_to_markdown

# route_tag (R2 metadata) -> archive source. Tags not listed are out of scope and skipped.
ROUTE_SOURCES = {
    "levine": "levine",
    "money-stuff": "levine",
    "moneystuff": "levine",
    "bloomberg": "levine",
    "yglesias": "yglesias",
    "slowboring": "yglesias",
    "acx": "acx",
}
# Substack subdomain / sender hints for emails with no route_tag (the local drop dir).
SUBDOMAIN_SOURCES = {"astralcodexten": "acx", "slowboring": "yglesias"}
PAYWALL_MARKER = 'data-component-name="Paywall"'
_ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class EmailOutcome:
    status: str  # archived | unchanged | skipped
    reason: str = ""
    doc: Document | None = None


# -- parsing helpers ----------------------------------------------------------------------


def _html_part(msg: Message) -> str | None:
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return None


def _date(msg: Message) -> datetime | None:
    try:
        d = email.utils.parsedate_to_datetime(msg.get("Date", ""))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _subject(msg: Message) -> str:
    from email.header import decode_header, make_header

    raw = msg.get("Subject", "")
    try:
        text = str(make_header(decode_header(str(raw))))
    except (ValueError, LookupError):
        text = str(raw)
    return re.sub(r"\s+", " ", text).strip()


def mailgun_vars(msg: Message) -> dict | None:
    raw = msg.get("X-Mailgun-Variables")
    if not raw:
        return None
    try:
        v = json.loads(re.sub(r"\s+", " ", str(raw)))
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def classify(msg: Message, route_tag: str | None) -> str | None:
    if route_tag:
        return ROUTE_SOURCES.get(route_tag.strip().lower())
    v = mailgun_vars(msg) or {}
    sub = str(v.get("subdomain", "")).lower()
    if sub in SUBDOMAIN_SOURCES:
        return SUBDOMAIN_SOURCES[sub]
    sender = str(msg.get("From", "")).lower()
    for hint, source in SUBDOMAIN_SOURCES.items():
        if hint in sender:
            return source
    if "bloomberg" in sender and "money stuff" in _subject(msg).lower():
        return "levine"
    return None


# -- Substack -----------------------------------------------------------------------------


def substack_document(msg: Message, source: str) -> EmailOutcome:
    v = mailgun_vars(msg)
    if v is None:
        return EmailOutcome("skipped", "no X-Mailgun-Variables")
    if v.get("category") != "post":
        return EmailOutcome("skipped", f"category={v.get('category')}")
    if not v.get("post_id") or not v.get("publication_id"):
        return EmailOutcome("skipped", "no post_id/publication_id")
    html = _html_part(msg)
    if not html:
        return EmailOutcome("skipped", "no html part")
    if PAYWALL_MARKER in html:
        return EmailOutcome("skipped", "paywall preview (truncated)")
    soup = BeautifulSoup(html, "html.parser")
    body_el = soup.select_one("div.body.markup") or soup.select_one("div.markup")
    if body_el is None:
        return EmailOutcome("skipped", "no post body element")
    body = html_to_markdown(str(body_el))
    m = re.search(r"<(https?://[^>]+/p/[^>]+)>", str(msg.get("List-Post", "")))
    url = m.group(1).split("?")[0] if m else ""
    d = _date(msg)
    sender = email.utils.parseaddr(str(msg.get("From", "")))[0]
    return EmailOutcome("archived", doc=Document(
        key=f"substack:{v['publication_id']}:{v['post_id']}",
        source=source,
        url=url,
        title=_subject(msg),
        author=sender,
        published=d.astimezone(UTC).date().isoformat() if d else "",
        audience=str(v.get("post_audience") or "unknown"),
        origin="email",
        fetched_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        body=body,
    ))


# -- Money Stuff --------------------------------------------------------------------------

_LEVINE_URL = re.compile(
    r"https://www\.bloomberg\.com/opinion/newsletters/\d{4}-\d{2}-\d{2}/[^/?#\s\"'<>]+", re.I)


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9\s-]", "", text.lower().strip())
    return re.sub(r"-+", "-", re.sub(r"\s+", "-", s)).strip("-")


def levine_document(msg: Message) -> EmailOutcome:
    html = _html_part(msg)
    if not html:
        return EmailOutcome("skipped", "no html part")
    subject = _subject(msg)
    title = re.sub(r"^Money Stuff:\s*", "", subject, flags=re.I)
    d = _date(msg)
    date_et = d.astimezone(_ET).date().isoformat() if d else ""
    m = _LEVINE_URL.search(html)
    if m:
        url = m.group(0)
    elif date_et and _slug(title):
        # Same inference my-podcasts uses; deterministic (no shortlink resolution).
        url = f"https://www.bloomberg.com/opinion/newsletters/{date_et}/{_slug(title)}"
    else:
        return EmailOutcome("skipped", "no date/subject to key on")
    md = html_to_markdown(html)
    # Keep the newsletter itself: after the "View in browser" header, before the footer.
    start = md.find("View in browser")
    if start != -1:
        md = md[md.find("\n", start) + 1 :]
    for footer in ("Follow Us", "Like getting this newsletter?", "You received this message"):
        cut = md.find(footer)
        if cut != -1:
            md = md[:cut]
    md = md.replace("\u200c", "").replace("\u200b", "").strip() + "\n"
    return EmailOutcome("archived", doc=Document(
        key=url, source="levine", url=url, title=title, author="Matt Levine",
        published=date_et, audience="everyone", origin="email",
        fetched_at=datetime.now(UTC).replace(microsecond=0).isoformat(), body=md,
    ))


def email_to_document(raw: bytes, route_tag: str | None) -> tuple[str | None, EmailOutcome]:
    msg = email.message_from_bytes(raw, policy=email.policy.compat32)
    source = classify(msg, route_tag)
    if source is None:
        return None, EmailOutcome("skipped", f"out of scope (route_tag={route_tag})")
    if source == "levine":
        return source, levine_document(msg)
    return source, substack_document(msg, source)


# -- state + ingest -----------------------------------------------------------------------

_SCHEMA = """
create table if not exists email_seen (
  origin text not null, id text not null,       -- ('r2', key) | ('local', filename)
  source text, status text not null, reason text, doc_key text, processed_at text not null,
  primary key (origin, id)
);
"""


@dataclass
class IngestReport:
    origin: str
    seen: int = 0
    archived: int = 0
    unchanged: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    errors: int = 0


def _has_api_body(idx: Index, key: str) -> bool:
    """True if the API already archived this post with a body: the API copy is the better
    text (no email chrome), so an email never replaces it. An earlier *email* copy may be
    replaced (that is how a parser fix reaches old emails on ``--reprocess``)."""
    p = idx.path_for(key)
    if p is None or not p.exists():
        return False
    try:
        d = read_doc(p)
    except (ValueError, KeyError, TypeError, OSError):
        return False
    return d.origin != "email" and bool(d.body.strip())


def ingest(
    root: Path,
    idx: Index,
    origin: str,
    items: Iterable[tuple[str, Loader]],
    *,
    reprocess: bool = False,
    log: Callable[[str], None] = lambda s: None,
) -> IngestReport:
    """``items`` yields ``(id, load)``; ``load()`` returns ``(raw_bytes, route_tag)``.
    Already-seen ids are skipped without calling the loader unless ``reprocess``."""
    conn = sqlite3.connect(root / "state.sqlite3", timeout=60)
    conn.executescript(_SCHEMA)
    seen = {r[0] for r in conn.execute("select id from email_seen where origin=?", (origin,))}
    report = IngestReport(origin)
    for item_id, load in items:
        if item_id in seen and not reprocess:
            continue
        report.seen += 1
        try:
            raw, route_tag = load()
            source, out = email_to_document(raw, route_tag)
        except Exception as e:  # one bad email must not stop the run
            report.errors += 1
            log(f"{origin}:{item_id}: {type(e).__name__}: {e}")
            continue  # not recorded: retried next run
        status, reason, key = out.status, out.reason, None
        if out.doc is not None:
            key = out.doc.key
            raw_dir = root / "raw" / "email" / (source or "unknown")
            raw_dir.mkdir(parents=True, exist_ok=True)
            name = re.sub(r"[^A-Za-z0-9._-]", "_", item_id.rsplit("/", 1)[-1])
            (raw_dir / (name if name.endswith(".eml") else name + ".eml")).write_bytes(raw)
            if out.doc.key.startswith("substack:") and _has_api_body(idx, out.doc.key):
                status, reason = "unchanged", "API copy already has a body"
            else:
                _, changed = save(idx, out.doc)
                status = "archived" if changed else "unchanged"
        if status == "archived":
            report.archived += 1
        elif status == "unchanged":
            report.unchanged += 1
        else:
            report.skipped[reason] = report.skipped.get(reason, 0) + 1
        with conn:
            conn.execute(
                "insert or replace into email_seen values (?,?,?,?,?,?,?)",
                (origin, item_id, source, status, reason, key,
                 datetime.now(UTC).replace(microsecond=0).isoformat()),
            )
    conn.close()
    return report


Loader = Callable[[], tuple[bytes, str | None]]


def local_items(root: Path) -> Iterator[tuple[str, Loader]]:
    inbox = root / "inbox-eml"
    if not inbox.is_dir():
        return
    for p in sorted(inbox.glob("*.eml")):
        yield p.name, (lambda p=p: (p.read_bytes(), None))


def r2_items(client, bucket: str = "my-podcasts", prefix: str = "inbox/raw/"
             ) -> Iterator[tuple[str, Loader]]:  # pragma: no cover - thin boto3 glue
    """List R2 objects; a GET (only for unseen keys) returns body and route_tag metadata."""
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):

            def load(key: str = obj["Key"]) -> tuple[bytes, str | None]:
                r = client.get_object(Bucket=bucket, Key=key)
                return r["Body"].read(), (r.get("Metadata") or {}).get("route_tag")

            yield obj["Key"], load
