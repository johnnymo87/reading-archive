from __future__ import annotations

from datetime import date
from pathlib import Path

from reading_archive.index import Index
from reading_archive.status import find_gaps, source_status
from tests.conftest import make_doc


def test_find_gaps_uses_median_interval_with_floor() -> None:
    days = [date(2026, 1, d) for d in range(1, 11)] + [date(2026, 3, 1), date(2026, 3, 2)]
    gaps = find_gaps(days)
    assert gaps == [(date(2026, 1, 10), date(2026, 3, 1))]
    assert find_gaps([date(2026, 1, 1), date(2026, 1, 10)]) == []  # under 14-day floor


def test_source_status(root: Path) -> None:
    idx = Index.open(root)
    for i, d in enumerate(["2026-06-01", "2026-06-02", "2026-06-03", "2026-09-25", "2026-09-26"]):
        idx.upsert(make_doc(key=f"k{i}", source="levine", published=d))
    idx.upsert(make_doc(key="p", source="levine", published="2026-09-27", audience="only_paid", body=""))
    st = source_status(idx, "levine", today=date(2026, 10, 1))
    assert st.documents == 6
    assert st.first == date(2026, 6, 1) and st.last == date(2026, 9, 27)
    assert st.newest_age_days == 4
    assert st.paywalled == 1
    assert st.gaps == [(date(2026, 6, 3), date(2026, 9, 25))]
