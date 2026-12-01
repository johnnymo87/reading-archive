from __future__ import annotations

from reading_archive.sections import split_sections


def test_splits_on_headings_h1_to_h4() -> None:
    md = "Intro line.\n\n## Alpha\n\nA text.\n\n#### Beta\n\nB text.\n\n##### not a split\n\nC.\n"
    secs = split_sections(md)
    assert [s.heading for s in secs] == ["", "Alpha", "Beta"]
    assert secs[0].text == "Intro line."
    assert "##### not a split" in secs[2].text


def test_heading_inside_code_fence_is_not_a_split() -> None:
    md = "## Real\n\n```\n# comment\n```\n"
    assert [s.heading for s in split_sections(md)] == ["Real"]


def test_long_sections_window_on_paragraphs() -> None:
    para = " ".join(["word"] * 150)
    md = "## Long\n\n" + "\n\n".join([para] * 6)  # 900 words
    secs = split_sections(md, window_words=400)
    assert len(secs) == 3
    assert all(s.heading == "Long" for s in secs)
    assert all(len(s.text.split()) <= 400 for s in secs)
    assert sum(len(s.text.split()) for s in secs) == 900


def test_single_giant_paragraph_is_hard_split() -> None:
    md = " ".join(["w"] * 1000)
    secs = split_sections(md, window_words=400)
    assert [len(s.text.split()) for s in secs] == [334, 334, 332]


def test_empty_sections_dropped() -> None:
    assert [s.heading for s in split_sections("## A\n\n## B\n\nbody\n")] == ["B"]
