from __future__ import annotations

from pathlib import Path

from reading_archive.index import Index, build_match_query
from reading_archive.store import write_doc
from tests.conftest import make_doc

AI185 = """Opening remarks about the week.

## Language Models Offer Mundane Utility

Coding assistants keep improving and people use them for spreadsheets.

## Drive to Survive

iLands gave agents a token budget; they die when their compute budget runs out.
Pip sent an email from an AI agent to Henry Shevlin asking for help.

## Aligning a Smarter Than Human Intelligence is Difficult

Interpretability results on sparse autoencoders.
"""


def _index(root: Path) -> Index:
    return Index.open(root)


def test_concept_query_finds_the_right_section(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(body=AI185))
    idx.upsert(
        make_doc(
            key="substack:2:1",
            source="acx",
            title="Book Review: Budgets",
            body="A long essay about household budgets and saving money.\n",
            url="https://www.astralcodexten.com/p/budgets",
        )
    )
    hits = idx.search("AI agent with a budget emailed people")
    assert hits[0].heading == "Drive to Survive"
    assert hits[0].url.endswith("ai-185-preference-cascade")
    assert "[" in hits[0].snippet  # highlighted


def test_title_is_not_overweighted(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(title="AI #1", body="## Cooking\n\nRecipes for soup.\n"))
    idx.upsert(make_doc(key="k2", title="Weekly notes", body="## Models\n\nAI AI AI progress.\n"))
    assert idx.search("AI")[0].heading == "Models"


def test_filters(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(key="a", source="zvi", published="2026-09-10", body="budget story"))
    idx.upsert(make_doc(key="b", source="acx", published="2026-03-01", body="budget story"))
    assert {h.key for h in idx.search("budget", source="acx")} == {"b"}
    assert {h.key for h in idx.search("budget", after="2026-06-01")} == {"a"}
    assert {h.key for h in idx.search("budget", before="2026-06-01")} == {"b"}


def test_upsert_replaces_old_sections(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(body="pelican content"))
    idx.upsert(make_doc(body="walrus content"))
    assert idx.search("pelican") == []
    assert len(idx.search("walrus")) == 1
    assert idx.conn.execute("select count(*) from sections_fts").fetchone()[0] == 1


def test_reindex_rebuilds_from_docs(root: Path) -> None:
    write_doc(root, make_doc(body=AI185))
    idx = _index(root)
    assert idx.search("iLands") == []
    n = idx.reindex()
    assert n == 1
    assert idx.search("iLands")[0].heading == "Drive to Survive"
    assert idx.reindex() == 1  # idempotent
    assert idx.conn.execute("select count(*) from documents").fetchone()[0] == 1


def test_get_by_key_and_url(root: Path) -> None:
    idx = _index(root)
    doc = make_doc(body=AI185)
    idx.upsert(doc)
    assert idx.get(doc.key)["title"] == doc.title
    assert idx.get(doc.url)["key"] == doc.key
    assert idx.get("nope") is None


def test_build_match_query() -> None:
    assert build_match_query("cold email, shut-off!") == '"cold" OR "email" OR "shut" OR "off"'
    assert build_match_query('"token budget" NEAR agent') == '"token budget" NEAR agent'
    assert build_match_query("the a an") == '"the" OR "a" OR "an"'


def test_unparseable_fts_syntax_falls_back(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(body="budget"))
    assert len(idx.search('"budget')) == 1  # unbalanced quote: treated as plain words


def test_reindex_drops_deleted_files(root: Path) -> None:
    p, _ = write_doc(root, make_doc(body="pelican"))
    idx = _index(root)
    idx.reindex()
    p.unlink()
    assert idx.reindex() == 0
    assert idx.search("pelican") == []
    assert idx.conn.execute("select count(*) from sections").fetchone()[0] == 0


def test_save_moves_retitled_doc_via_index(root: Path) -> None:
    from reading_archive.archive import save

    idx = _index(root)
    p1, _ = save(idx, make_doc(title="Old"))
    p2, changed = save(idx, make_doc(title="New"))
    assert changed and p1 != p2 and not p1.exists() and p2.exists()
    assert idx.path_for("substack:1:100") == p2
    _, changed = save(idx, make_doc(title="New"))
    assert not changed
    assert idx.reindex() == 1 and idx.duplicates == []


def test_reindex_reports_duplicate_keys(root: Path) -> None:
    write_doc(root, make_doc(title="One"))
    write_doc(root, make_doc(title="Two"), search=False)  # wrote around the index
    idx = _index(root)
    assert idx.reindex() == 1
    assert len(idx.duplicates) == 1


def test_reindex_is_a_full_rebuild(root: Path, monkeypatch) -> None:
    import reading_archive.sections as sections

    write_doc(root, make_doc(body="\n\n".join([" ".join(["w"] * 100)] * 6)))
    idx = _index(root)
    idx.reindex()
    assert idx.conn.execute("select count(*) from sections").fetchone()[0] == 2
    monkeypatch.setattr(sections, "WINDOW_WORDS", 200)
    monkeypatch.setattr("reading_archive.index.split_sections",
                        lambda md: sections.split_sections(md, window_words=200))
    idx.reindex()
    assert idx.conn.execute("select count(*) from sections").fetchone()[0] == 3


def test_reindex_survives_bad_files_and_skips_non_docs(root: Path) -> None:
    write_doc(root, make_doc(body="pelican"))
    bad = root / "docs/zvi/2026/2026-01-01-bad.md"
    bad.write_text("---\ntitle: Hand edited\n---\n\nx")
    (root / "docs/README.md").write_text("# not a doc\n")
    idx = _index(root)
    assert idx.reindex() == 1
    assert [p for p, _ in idx.errors] == [bad]
    assert len(idx.search("pelican")) == 1


def test_before_excludes_undated(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(key="u", published="", body="budget"))
    assert idx.search("budget", before="2000-01-01") == []


def test_index_open_requires_sentinel(tmp_path: Path) -> None:
    import pytest

    from reading_archive.config import ArchiveRootMissing

    with pytest.raises(ArchiveRootMissing):
        Index.open(tmp_path)


def test_link_targets_are_not_indexed(root: Path) -> None:
    from reading_archive.index import searchable_text

    assert searchable_text("see [this](https://x.com/how-a-cold-email-works) and https://y.org/cold") == "see [this] and  "
    idx = _index(root)
    idx.upsert(make_doc(body="read [here](https://lesswrong.com/how-a-cold-email-works)"))
    assert idx.search("cold") == []


def test_one_hit_per_document_by_default(root: Path) -> None:
    idx = _index(root)
    idx.upsert(make_doc(body="## A\n\nbudget here\n\n## B\n\nbudget there\n"))
    assert len(idx.search("budget")) == 1
    assert len(idx.search("budget", per_doc=None)) == 2
