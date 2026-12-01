from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from reading_archive.config import SENTINEL_NAME
from reading_archive.model import Document


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path / "archive"
    r.mkdir()
    (r / SENTINEL_NAME).write_text("reading-archive root\n")
    monkeypatch.setenv("READING_ARCHIVE_ROOT", str(r))
    return r


def make_doc(
    key: str = "substack:1:100",
    *,
    source: str = "zvi",
    title: str = "AI #185: Preference Cascade",
    published: str = "2026-09-10",
    body: str = "## Drive to Survive\n\nAgents were given a token budget.\n",
    url: str = "https://thezvi.substack.com/p/ai-185-preference-cascade",
    audience: str = "everyone",
) -> Document:
    return Document(
        key=key,
        source=source,
        url=url,
        title=title,
        author="Zvi Mowshowitz",
        published=published,
        audience=audience,
        origin="test",
        fetched_at=datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
        body=body,
    )
