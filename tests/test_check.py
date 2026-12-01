from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reading_archive import substack
from reading_archive.backup import backup
from reading_archive.check import (
    REPEAT_DAYS,
    RUN_LABELS,
    Problem,
    acknowledge,
    due,
    find_problems,
    record_sync_ok,
)
from reading_archive.cli import main
from reading_archive.index import Index
from tests.conftest import make_doc

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _healthy(root: Path, idx: Index) -> None:
    for i, src in enumerate(("zvi", "acx", "yglesias", "levine")):
        idx.upsert(make_doc(key=f"k{i}", source=src, published="2026-11-30"))
    conn = substack._state(root)
    for src in substack.SOURCES:
        substack._store_sitemap(conn, src.name, {"a": "", "b": ""})
        for slug in ("a", "b"):
            substack._record(conn, src.name, slug, "ok")
    conn.close()
    for name in [s.name for s in substack.SOURCES] + list(RUN_LABELS):
        record_sync_ok(root, name, now=NOW - timedelta(hours=6))


def _ids(ps: list[Problem]) -> set[str]:
    return {p.id for p in ps}


def test_healthy_archive_has_no_problems(root: Path) -> None:
    idx = Index.open(root)
    _healthy(root, idx)
    assert find_problems(idx, now=NOW) == []


def test_detects_stale_empty_and_sync_problems(root: Path) -> None:
    idx = Index.open(root)
    idx.upsert(make_doc(key="z", source="zvi", published="2026-11-01"))  # 30 days old
    ids = _ids(find_problems(idx, now=NOW))
    assert "stale:zvi" in ids
    assert {"empty:acx", "empty:yglesias", "empty:levine"} <= ids
    assert {"nositemap:zvi", "nositemap:acx", "nositemap:yglesias"} <= ids
    assert {"nosync:zvi", "nosync:email"} <= ids
    record_sync_ok(root, "email-items", now=NOW - timedelta(days=4))
    [p] = [p for p in find_problems(idx, now=NOW) if p.id == "syncstale:email-items"]
    assert p.text.startswith("email: some messages have failed to parse on every run for 4 days")


def test_detects_given_up_dropped_and_shrunk(root: Path) -> None:
    idx = Index.open(root)
    _healthy(root, idx)
    conn = substack._state(root)
    for _ in range(substack.MAX_ATTEMPTS):
        substack._record(conn, "zvi", "a", "error", error="500")
    substack._store_sitemap(conn, "acx", {"a": ""})  # b dropped
    substack._store_sitemap(conn, "yglesias", {"a": "", "c": ""})
    substack._store_sitemap(conn, "yglesias", {"a": ""})  # c dropped too
    conn.close()
    ps = {p.id.rsplit(":", 1)[0]: p for p in find_problems(idx, now=NOW)}
    assert set(ps) == {"gaveup:zvi", "dropped:acx", "dropped:yglesias"}
    assert ps["dropped:yglesias"].text == ("yglesias: 2 post(s) disappeared from the sitemap: "
                                           "b, c")
    assert ps["gaveup:zvi"].text.startswith("zvi: 1 post(s) gave up")


def test_mass_drop_is_one_bounded_line(root: Path) -> None:
    idx = Index.open(root)
    _healthy(root, idx)
    conn = substack._state(root)
    substack._store_sitemap(conn, "zvi", {f"s{i}": "" for i in range(1500)})
    substack._store_sitemap(conn, "zvi", {"a": ""})
    conn.close()
    [p] = find_problems(idx, now=NOW)
    assert p.text.startswith("zvi: 1501 post(s) disappeared") and len(p.text) < 300


def test_new_calendar_gap_only_when_recent(root: Path) -> None:
    idx = Index.open(root)
    _healthy(root, idx)
    for i, d in enumerate(["2026-09-01", "2026-09-02", "2026-09-03", "2026-11-28"]):
        idx.upsert(make_doc(key=f"l{i}", source="levine", published=d))
    assert "gap:levine:2026-09-03:2026-11-28" in _ids(find_problems(idx, now=NOW))
    later = NOW + timedelta(days=30)
    assert not any(i.startswith("gap:") for i in _ids(find_problems(idx, now=later)))


def _report(root: Path, ps: list[Problem], now: datetime) -> list[Problem]:
    out = due(root, ps, now=now)
    acknowledge(root, [p.id for p in out], now=now)
    return out


def test_due_events_once_conditions_repeat_and_cleared_forgotten(root: Path) -> None:
    ev = Problem("gaveup:zvi:a", "x", False)
    cond = Problem("stale:zvi", "y", True)
    assert due(root, [ev, cond], now=NOW) == [ev, cond]
    assert due(root, [ev, cond], now=NOW) == [ev, cond]  # checking alone records nothing
    assert _report(root, [ev, cond], NOW) == [ev, cond]
    assert _report(root, [ev, cond], NOW + timedelta(hours=12)) == []
    later = NOW + timedelta(days=REPEAT_DAYS)
    assert _report(root, [ev, cond], later) == [cond]
    # cleared, then back: new again
    assert _report(root, [cond], later + timedelta(hours=1)) == []
    assert _report(root, [ev, cond], later + timedelta(hours=2)) == [ev]


def test_cli_status_check_json_and_ack(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--check"]) == 1
    assert "zvi: no documents at all" in capsys.readouterr().out
    assert main(["status", "--check", "--json"]) == 1  # still due: nothing acked
    items = json.loads(capsys.readouterr().out)
    assert {"id": "empty:zvi", "text": "zvi: no documents at all"} in items
    assert main(["status", "--ack", *[i["id"] for i in items]]) == 0
    assert main(["status", "--check"]) == 0
    assert "not re-reported" in capsys.readouterr().err


def test_cli_crash_exits_3(root: Path, monkeypatch: pytest.MonkeyPatch,
                           capsys: pytest.CaptureFixture[str]) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("reading_archive.check.find_problems", boom)
    assert main(["status", "--check"]) == 3
    assert "disk full" in capsys.readouterr().err


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout


def test_backup_commits_and_pushes(root: Path, tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    # Throwaway repos with no configured identity: the env identity is test-only.
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "test@example.invalid")
    docs = root / "docs"
    docs.mkdir()
    assert backup(root) == 2  # not a repo yet
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    _git(docs, "init", "-q", "-b", "main")
    _git(docs, "remote", "add", "origin", str(remote))
    (docs / "zvi").mkdir()
    (docs / "zvi" / "a.md").write_text("hello\n")
    (docs / "zvi" / "b.md.tmp").write_text("half\n")
    assert backup(root) == 0
    assert _git(docs, "ls-files").split() == [".gitignore", "zvi/a.md"]
    assert "2 file(s)" in _git(remote, "log", "-1", "--format=%s", "main")
    assert backup(root) == 0  # nothing new: no empty commit
    assert _git(remote, "rev-list", "--count", "main").strip() == "1"
