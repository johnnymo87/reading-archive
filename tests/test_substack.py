from __future__ import annotations

import json
from pathlib import Path

import pytest

from reading_archive.index import Index
from reading_archive.substack import (
    SOURCES,
    FetchResult,
    SubstackSource,
    html_to_markdown,
    parse_sitemap,
    post_to_document,
    reconcile,
    sync_source,
)

SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://thezvi.substack.com/p/ai-185-preference-cascade</loc><lastmod>2026-09-10</lastmod></url>
<url><loc>https://thezvi.substack.com/p/paid-thing</loc><lastmod>2026-09-11</lastmod></url>
<url><loc>https://thezvi.substack.com/p/gone-post</loc></url>
<url><loc>https://thezvi.substack.com/about</loc></url>
<url><loc>https://thezvi.substack.com/p/ai-185-preference-cascade/comments</loc></url>
</urlset>"""

SRC = SubstackSource("zvi", "https://thezvi.substack.com")


def post(slug: str, pid: int, *, audience: str = "everyone", body: str | None = None) -> dict:
    return {
        "id": pid,
        "publication_id": 573100,
        "slug": slug,
        "title": f"Title {slug}",
        "subtitle": "",
        "post_date": "2026-09-10T15:04:37.282Z",
        "audience": audience,
        "canonical_url": f"https://thezvi.substack.com/p/{slug}",
        "type": "newsletter",
        "publishedBylines": [{"name": "Zvi Mowshowitz"}],
        "body_html": body,
    }


class FakeHttp:
    def __init__(self, responses: dict[str, FetchResult]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str) -> FetchResult:
        self.calls.append(url)
        return self.responses.get(url, FetchResult(404, None))


def ok_json(d: dict) -> FetchResult:
    return FetchResult(200, json.dumps(d))


def api(slug: str) -> str:
    return f"https://thezvi.substack.com/api/v1/posts/{slug}"


def test_parse_sitemap_keeps_only_post_slugs() -> None:
    assert parse_sitemap(SITEMAP) == ["ai-185-preference-cascade", "paid-thing", "gone-post"]


def test_html_to_markdown_keeps_headings_and_drops_chrome() -> None:
    md = html_to_markdown(
        "<p>Intro <a href='https://x'>link</a></p><h4>Drive to Survive</h4><p>Text.</p>"
        "<div class='subscription-widget-wrap'><p>Subscribe now</p></div>"
        "<figure><img src='a.png'><figcaption>Cap</figcaption></figure>"
    )
    assert "#### Drive to Survive" in md
    assert "Subscribe now" not in md
    assert "Intro [link](https://x)" in md
    assert "Cap" in md and "a.png" not in md


def test_post_to_document() -> None:
    doc = post_to_document(SRC, post("ai-185", 214023786, body="<h4>H</h4><p>T</p>"))
    assert doc.key == "substack:573100:214023786"
    assert doc.published == "2026-09-10"
    assert doc.author == "Zvi Mowshowitz"
    assert doc.audience == "everyone"
    assert "#### H" in doc.body
    paid = post_to_document(SRC, post("p", 2, audience="only_paid", body=None))
    assert paid.body == "" and paid.audience == "only_paid"


def test_sync_fetches_new_slugs_and_records_outcomes(root: Path) -> None:
    http = FakeHttp({
        "https://thezvi.substack.com/sitemap.xml": FetchResult(200, SITEMAP),
        api("ai-185-preference-cascade"): ok_json(
            post("ai-185-preference-cascade", 1, body="<h4>Drive to Survive</h4><p>token budget</p>")),
        api("paid-thing"): ok_json(post("paid-thing", 2, audience="only_paid")),
    })
    idx = Index.open(root)
    report = sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    assert report.fetched == 2 and report.paywalled == 1 and report.gone == 1
    assert idx.search("token budget")[0].heading == "Drive to Survive"
    assert (root / "raw/substack/zvi/1.json").exists()  # raw kept as truth

    # Second run: nothing to fetch except the sitemap.
    http.calls.clear()
    report2 = sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    assert http.calls == ["https://thezvi.substack.com/sitemap.xml"]
    assert report2.fetched == 0


def test_transient_errors_retry_and_cap(root: Path) -> None:
    http = FakeHttp({
        "https://thezvi.substack.com/sitemap.xml": FetchResult(
            200, SITEMAP.replace("paid-thing", "x").replace("gone-post", "y")),
        api("ai-185-preference-cascade"): FetchResult(500, None),
    })
    idx = Index.open(root)
    for _ in range(5):
        sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    assert http.calls.count(api("ai-185-preference-cascade")) == 3  # MAX_ATTEMPTS
    rec = reconcile(root, SRC)
    assert "ai-185-preference-cascade" in rec.missing
    assert "ai-185-preference-cascade" in rec.given_up


def test_429_stops_the_run(root: Path) -> None:
    http = FakeHttp({
        "https://thezvi.substack.com/sitemap.xml": FetchResult(200, SITEMAP),
        api("ai-185-preference-cascade"): FetchResult(429, None),
    })
    slept: list[float] = []
    report = sync_source(root, Index.open(root), SRC, http=http, sleep=slept.append)
    assert report.rate_limited
    assert api("paid-thing") not in http.calls
    assert slept  # backed off before giving up


def test_limit(root: Path) -> None:
    http = FakeHttp({
        "https://thezvi.substack.com/sitemap.xml": FetchResult(200, SITEMAP),
        api("ai-185-preference-cascade"): ok_json(post("ai-185-preference-cascade", 1, body="<p>x</p>")),
        api("paid-thing"): ok_json(post("paid-thing", 2, body="<p>y</p>")),
    })
    report = sync_source(root, Index.open(root), SRC, http=http, sleep=lambda s: None, limit=1)
    assert report.fetched == 1


def test_sitemap_shrink_is_reported(root: Path) -> None:
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": FetchResult(200, SITEMAP)})
    idx = Index.open(root)
    sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    http.responses["https://thezvi.substack.com/sitemap.xml"] = FetchResult(
        200, SITEMAP.replace("<url><loc>https://thezvi.substack.com/p/gone-post</loc></url>", ""))
    sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    rec = reconcile(root, SRC)
    assert rec.sitemap_counts[-2:] == [3, 2]
    assert rec.shrank


def test_sitemap_failure_raises(root: Path) -> None:
    http = FakeHttp({})
    with pytest.raises(RuntimeError, match="sitemap"):
        sync_source(root, Index.open(root), SRC, http=http, sleep=lambda s: None)


def test_known_sources() -> None:
    assert {s.name for s in SOURCES} == {"zvi", "acx", "yglesias"}


def _sm(*slugs: str) -> FetchResult:
    urls = "".join(f"<url><loc>https://thezvi.substack.com/p/{s}</loc></url>" for s in slugs)
    return FetchResult(200, f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>')


def test_reconcile_is_set_based(root: Path) -> None:
    responses = {api(s): ok_json(post(s, i, body="<p>x</p>")) for i, s in enumerate("abc")}
    http = FakeHttp({**responses, "https://thezvi.substack.com/sitemap.xml": _sm("a", "b", "c")})
    idx = Index.open(root)
    sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    # b renamed to b2 (unfetched), c removed, d new: a count comparison would see 3 == 3.
    http.responses["https://thezvi.substack.com/sitemap.xml"] = _sm("a", "b2", "d")
    sync_source(root, idx, SRC, http=http, sleep=lambda s: None, limit=0)
    rec = reconcile(root, SRC)
    assert rec.expected == 3 and rec.ok == 1 and rec.unattempted == 2
    assert sorted(rec.dropped) == ["b", "c"] and rec.shrank


def test_paywalled_fetch_never_clobbers_existing_body(root: Path) -> None:
    from reading_archive.archive import save

    idx = Index.open(root)
    from dataclasses import replace

    full = post_to_document(SRC, post("p", 7, audience="only_paid", body="<p>email text</p>"))
    save(idx, replace(full, origin="email"))
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": _sm("p"),
                     api("p"): ok_json(post("p", 7, audience="only_paid"))})
    sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    assert len(idx.search("email text")) == 1


def test_circuit_breaker_stops_without_charging_everyone(root: Path) -> None:
    slugs = [f"s{i}" for i in range(10)]
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": _sm(*slugs),
                     **{api(s): FetchResult(503, None) for s in slugs}})
    r = sync_source(root, Index.open(root), SRC, http=http, sleep=lambda s: None)
    assert r.rate_limited
    assert len([c for c in http.calls if "/api/" in c]) == 5
    rec = reconcile(root, SRC)
    assert len(rec.missing) == 4 and rec.unattempted == 6


def test_retry_failed_resets_budget(root: Path) -> None:
    from reading_archive.substack import retry_failed

    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": _sm("a"),
                     api("a"): FetchResult(500, None)})
    idx = Index.open(root)
    for _ in range(4):
        sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    assert reconcile(root, SRC).given_up == ["a"]
    assert retry_failed(root, SRC) == 1
    http.responses[api("a")] = ok_json(post("a", 1, body="<p>x</p>"))
    sync_source(root, idx, SRC, http=http, sleep=lambda s: None)
    assert reconcile(root, SRC).ok == 1


def test_html_sitemap_is_a_source_failure(root: Path) -> None:
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": FetchResult(200, "<html><body>challenge")})
    with pytest.raises(RuntimeError, match="unparseable"):
        sync_source(root, Index.open(root), SRC, http=http, sleep=lambda s: None)


def test_sync_lock(root: Path) -> None:
    from reading_archive.substack import SyncLocked, sync_lock

    with sync_lock(root), pytest.raises(SyncLocked), sync_lock(root):
        pass


def test_footnotes_underscores_superscripts_embeds() -> None:
    md = html_to_markdown(
        '<p>Claim<a class="footnote-anchor" href="#footnote-1" id="footnote-anchor-1">1</a> by '
        '@unusual_whales, n<sup>4</sup>.</p>'
        '<div class="youtube-wrap" data-component-name="Youtube2ToDOM" '
        'data-attrs=\'{"videoId":"x","url":"https://youtu.be/x"}\'></div>'
        '<div class="footnote"><a class="footnote-number" href="#footnote-anchor-1">1</a>'
        '<div class="footnote-content"><p>The source.</p></div></div>'
    )
    assert "Claim[^1]" in md
    assert "[^1]: The source." in md
    assert "@unusual_whales" in md
    assert "n^4" in md
    assert "[embed: Youtube2 https://youtu.be/x]" in md


def test_paid_preview_is_paywalled_not_ok(root: Path) -> None:
    from reading_archive.substack import is_preview

    teaser = post("t", 9, audience="only_paid", body="<p>" + "word " * 300 + "The order c</p>")
    teaser["truncated_body_text"] = "word word"
    teaser["wordcount"] = 1693
    assert is_preview(teaser)
    assert post_to_document(SRC, teaser).body == ""
    short = post("s", 10, audience="only_paid", body="<p>" + "word " * 300 + "</p>")
    short["wordcount"] = 1693
    assert is_preview(short)
    full = post("f", 11, audience="only_paid", body="<p>" + "word " * 1700 + "</p>")
    full["wordcount"] = 1693
    assert not is_preview(full)
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": _sm("t"), api("t"): ok_json(teaser)})
    r = sync_source(root, Index.open(root), SRC, http=http, sleep=lambda s: None)
    assert r.paywalled == 1


def test_real_tables_survive_empty_layout_tables_do_not() -> None:
    md = html_to_markdown("<table><tr><td></td></tr></table><table><tr><th>A</th></tr>"
                          "<tr><td>1</td></tr></table>")
    assert "| A |" in md and "| --- |" in md and md.count("|") == 6


def test_rederive_from_raw(root: Path) -> None:
    from reading_archive.substack import rederive

    teaser = post("t", 9, audience="only_paid", body="<p>teaser words</p>")
    raw = root / "raw/substack/zvi"
    raw.mkdir(parents=True)
    (raw / "9.json").write_text(json.dumps(teaser))
    idx = Index.open(root)
    from reading_archive.archive import save
    save(idx, post_to_document(SRC, {**teaser, "audience": "everyone"}))  # old parser's view
    assert len(idx.search("teaser")) == 1
    teaser["truncated_body_text"] = "x"
    (raw / "9.json").write_text(json.dumps(teaser))
    assert rederive(root, idx, SRC) == (1, 1)
    assert idx.search("teaser") == []


def test_paid_posts_before_paid_since_are_not_kept(root: Path) -> None:
    from reading_archive.archive import save
    from reading_archive.substack import rederive

    src = SubstackSource("zvi", "https://thezvi.substack.com", paid_since="2026-09-11")
    old_paid = post("t", 9, audience="only_paid", body="")  # 2026-09-10: before the cutoff
    old_free = post("ai-185-preference-cascade", 1, body="<p>free words</p>")
    new_paid = {**post("paid-thing", 2, audience="only_paid", body=""),
                "post_date": "2026-09-12T00:00:00Z"}
    idx = Index.open(root)
    stale = save(idx, post_to_document(src, old_paid))[0]  # written before the cutoff existed
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": _sm("t", "paid-thing",
                                                                   "ai-185-preference-cascade"),
                     api("t"): ok_json(old_paid), api("paid-thing"): ok_json(new_paid),
                     api("ai-185-preference-cascade"): ok_json(old_free)})
    r = sync_source(root, idx, src, http=http, sleep=lambda s: None)
    assert r.paywalled == 2 and r.errors == 0
    keys = {row[0] for row in idx.conn.execute("select key from documents")}
    assert keys == {"substack:573100:1", "substack:573100:2"}
    assert not stale.exists()
    rec = reconcile(root, src)
    assert (rec.ok, rec.paywalled, rec.missing, rec.unattempted) == (1, 2, [], 0)
    from reading_archive import status
    monkey_sources = (src,)
    import reading_archive.substack as sub
    orig, sub.SOURCES = sub.SOURCES, monkey_sources
    try:
        assert "2 paywalled (1 published before 2026-09-11, not kept)" in \
            status._substack_notes(idx, "zvi")[0]
    finally:
        sub.SOURCES = orig
    # nothing re-fetches it, and rederive does not resurrect it
    http.calls.clear()
    sync_source(root, idx, src, http=http, sleep=lambda s: None)
    assert http.calls == ["https://thezvi.substack.com/sitemap.xml"]
    rederive(root, idx, src)
    assert "substack:573100:9" not in {row[0] for row in idx.conn.execute("select key from documents")}


def test_paid_since_keeps_an_email_body(root: Path) -> None:
    from dataclasses import replace

    from reading_archive.archive import save

    src = SubstackSource("zvi", "https://thezvi.substack.com", paid_since="2026-09-11")
    old_paid = post("t", 9, audience="only_paid", body="")
    idx = Index.open(root)
    save(idx, replace(post_to_document(src, old_paid), origin="email", body="the paid text\n"))
    http = FakeHttp({"https://thezvi.substack.com/sitemap.xml": _sm("t"), api("t"): ok_json(old_paid)})
    sync_source(root, idx, src, http=http, sleep=lambda s: None)
    assert len(idx.search("paid text")) == 1
