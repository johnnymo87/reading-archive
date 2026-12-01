from __future__ import annotations

import json
from email.message import EmailMessage
from pathlib import Path

from reading_archive.archive import save
from reading_archive.emails import email_to_document, ingest, local_items
from reading_archive.index import Index
from tests.conftest import make_doc


def substack_email(*, audience: str = "only_paid", category: str = "post", preview: bool = False,
                   subdomain: str = "matthewyglesias", post_id: str = "220256943",
                   publication_id: str = "159185",
                   body: str = "<h3>The argument</h3><p>Moderates had wisdom.</p>") -> bytes:
    m = EmailMessage()
    m["Subject"] = "The lost wisdom of the Old Moderates"
    m["From"] = "Matthew Yglesias <slowboring@substack.com>"
    m["Date"] = "Fri, 16 Oct 2026 10:02:37 +0000"
    m["List-Post"] = "<https://www.slowboring.com/p/the-lost-wisdom-of-the-old-moderates>"
    m["X-Mailgun-Variables"] = json.dumps({
        "category": category, "post_audience": audience, "post_id": post_id,
        "post_type": "newsletter", "publication_id": publication_id, "subdomain": subdomain})
    paywall = '<div data-component-name="Paywall">Keep reading</div>' if preview else ""
    m.set_content("plain")
    m.add_alternative(
        f"<html><body><div class='header'>Slow Boring</div><div class='body markup'>{body}"
        f"{paywall}</div><div class='footer'>Unsubscribe</div></body></html>", subtype="html")
    return m.as_bytes()


def levine_email(with_url: bool = True) -> bytes:
    m = EmailMessage()
    m["Subject"] = "Money Stuff: Lever the Predictions"
    m["From"] = '"Matt Levine" <noreply@news.bloomberg.com>'
    m["Date"] = "Fri, 13 Mar 2026 01:07:35 +0000"  # 2026-03-12 in New York
    link = ('<a href="https://www.bloomberg.com/opinion/newsletters/2026-03-12/'
            'lever-the-predictions?utm=x">web</a>') if with_url else ""
    m.set_content("plain")
    m.add_alternative(
        "<html><body><p>Money Stuff</p><p>Leverage, NAV.</p><p>View in browser</p>"
        f"{link}<h2>Prediction market brokering</h2><p>The way the stock market works.</p>"
        "<h2>Things happen</h2><p>Links.</p><p>Follow Us</p><p>Subscribe to Bloomberg.com</p>"
        "</body></html>", subtype="html")
    return m.as_bytes()


def test_substack_paid_email_becomes_document() -> None:
    source, out = email_to_document(substack_email(), "yglesias")
    assert source == "yglesias" and out.status == "archived"
    d = out.doc
    assert d.key == "substack:159185:220256943"
    assert d.url == "https://www.slowboring.com/p/the-lost-wisdom-of-the-old-moderates"
    assert d.audience == "only_paid" and d.published == "2026-10-16"
    assert "### The argument" in d.body
    assert "Unsubscribe" not in d.body and "Slow Boring" not in d.body


def test_preview_and_non_posts_are_skipped() -> None:
    assert email_to_document(substack_email(preview=True), "yglesias")[1].reason.startswith(
        "paywall preview")
    assert email_to_document(substack_email(category="welcome"), "yglesias")[1].status == "skipped"
    assert email_to_document(substack_email(), "chinatalk")[1].reason.startswith("out of scope")


def test_local_drop_dir_classifies_by_publication_id() -> None:
    source, out = email_to_document(
        substack_email(subdomain="astralcodexten", publication_id="89120"), None)
    assert source == "acx" and out.status == "archived"
    # The real Slow Boring sender is matthewyglesias@, subdomain matthewyglesias.
    assert email_to_document(substack_email(), None)[0] == "yglesias"
    # R2 emails are classified by route tag only; an empty tag is out of scope, not sniffed.
    assert email_to_document(substack_email(), "")[1].status == "skipped"


def test_levine_email() -> None:
    source, out = email_to_document(levine_email(), "levine")
    d = out.doc
    assert source == "levine"
    assert d.key == d.url == ("https://www.bloomberg.com/opinion/newsletters/2026-03-12/"
                              "lever-the-predictions")
    assert d.title == "Lever the Predictions" and d.published == "2026-03-12"
    assert d.body.startswith("[web]") or d.body.startswith("##")
    assert "## Prediction market brokering" in d.body
    assert "Follow Us" not in d.body and "Subscribe" not in d.body
    _, out2 = email_to_document(levine_email(with_url=False), "levine")
    assert out2.doc.key == d.key  # subject inference lands on the same key


def test_ingest_fills_paywalled_doc_but_never_clobbers_a_body(root: Path) -> None:
    idx = Index.open(root)
    save(idx, make_doc(key="substack:159185:220256943", source="yglesias", body="",
                       audience="only_paid"))
    items = [("a.eml", lambda: (substack_email(), "yglesias"))]
    r = ingest(root, idx, "r2", items)
    assert r.archived == 1
    assert idx.search("Moderates wisdom")[0].key == "substack:159185:220256943"
    assert (root / "raw/email/yglesias/a.eml").exists()

    # A later email of the same post replaces the earlier *email* copy (parser fixes land)...
    other = [("b.eml", lambda: (substack_email(body="<p>different words</p>"), "yglesias"))]
    assert ingest(root, idx, "r2", other).archived == 1

    # ...but never a body the API fetched.
    save(idx, make_doc(key="substack:159185:220256943", source="yglesias", body="api words"))
    third = [("c.eml", lambda: (substack_email(body="<p>third words</p>"), "yglesias"))]
    assert ingest(root, idx, "r2", third).unchanged == 1
    assert idx.search("third") == [] and len(idx.search("api words")) == 1


def test_ingest_processes_each_email_once_and_survives_bad_ones(root: Path) -> None:
    idx = Index.open(root)
    calls: list[str] = []

    def loader(name: str, raw: bytes):
        def load():
            calls.append(name)
            return raw, "levine"
        return load

    def boom():
        raise ValueError("corrupt")

    items = [("x", loader("x", levine_email())), ("bad", boom)]
    r = ingest(root, idx, "r2", items)
    assert r.archived == 1 and r.errors == 1
    r = ingest(root, idx, "r2", [("x", loader("x", levine_email()))])
    assert calls == ["x"] and r.seen == 0
    r = ingest(root, idx, "r2", [("x", loader("x", levine_email()))], reprocess=True)
    assert r.unchanged == 1


def test_local_items(root: Path) -> None:
    (root / "inbox-eml").mkdir()
    (root / "inbox-eml/original_msg.eml").write_bytes(substack_email(publication_id="89120"))
    r = ingest(root, Index.open(root), "local", local_items(root))
    assert r.archived == 1
    # Same filename, different email (Gmail's default name): still processed.
    (root / "inbox-eml/original_msg.eml").write_bytes(
        substack_email(publication_id="89120", post_id="999"))
    assert ingest(root, Index.open(root), "local", local_items(root)).archived == 1


def test_encoded_subject_and_layout_tables() -> None:
    from email.header import Header

    raw = substack_email(body="<table><tr><td></td><td></td></tr></table><p>Real text.</p>")
    raw = raw.replace(b"Subject: The lost wisdom of the Old Moderates",
                      b"Subject: " + Header("Caf\u00e9 \u2014 wisdom", "utf-8").encode().encode())
    _, out = email_to_document(raw, "yglesias")
    assert out.doc.title == "Caf\u00e9 \u2014 wisdom"
    assert "|" not in out.doc.body and "Real text." in out.doc.body


def levine_with_subject(subject: str) -> bytes:
    return levine_email().replace(b"Money Stuff: Lever the Predictions", subject.encode())


def test_levine_slug_rules_and_non_issues() -> None:
    _, out = email_to_document(levine_with_subject("Money Stuff: Banks Aren't 401(k)s"), "levine")
    assert out.doc.key.endswith("/2026-03-12/banks-aren-t-401-k-s")
    assert email_to_document(levine_with_subject("Money Stuff: The Podcast: Ep 3"), "levine"
                             )[1].reason == "podcast announcement"
    assert email_to_document(levine_with_subject("test Bloomberg"), "levine"
                             )[1].reason == "not a Money Stuff issue"


def test_reprocess_rekey_removes_the_orphan(root: Path) -> None:
    idx = Index.open(root)
    ingest(root, idx, "r2", [("m", lambda: (levine_with_subject("Money Stuff: Old Key"), "levine"))])
    old = idx.conn.execute("select key, path from documents").fetchone()
    ingest(root, idx, "r2", [("m", lambda: (levine_with_subject("Money Stuff: New Key"), "levine"))],
           reprocess=True)
    keys = [r[0] for r in idx.conn.execute("select key from documents")]
    assert keys == [old["key"].replace("old-key", "new-key")]
    assert not (root / old["path"]).exists()


def test_email_fills_over_an_api_preview(root: Path) -> None:
    idx = Index.open(root)
    save(idx, make_doc(key="substack:159185:220256943", source="yglesias", body="teaser only",
                       audience="only_paid"))
    r = ingest(root, idx, "r2", [("a", lambda: (substack_email(), "yglesias"))])
    assert r.archived == 1 and len(idx.search("Moderates wisdom")) == 1
