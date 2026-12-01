from __future__ import annotations

import json
from pathlib import Path

import pytest

from reading_archive.cli import main
from reading_archive.store import write_doc
from tests.conftest import make_doc
from tests.test_index import AI185


def test_cli_reindex_search_show_status(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_doc(root, make_doc(body=AI185))
    assert main(["reindex"]) == 0
    capsys.readouterr()

    assert main(["search", "AI budget cold emailed people", "-n", "1"]) == 0
    out = capsys.readouterr().out
    assert "Drive to Survive" in out and "2026-09-10" in out and "zvi" in out

    assert main(["search", "iLands", "--json"]) == 0
    hits = json.loads(capsys.readouterr().out)
    assert hits[0]["key"] == "substack:1:100"

    assert main(["show", "substack:1:100"]) == 0
    assert "Henry Shevlin" in capsys.readouterr().out

    assert main(["status"]) == 0
    assert "zvi" in capsys.readouterr().out


def test_cli_refuses_without_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("READING_ARCHIVE_ROOT", str(tmp_path / "nope"))
    assert main(["status"]) == 2
    assert "sentinel" in capsys.readouterr().err


def test_cli_search_no_hits_exit_1(root: Path) -> None:
    assert main(["search", "zzzqqq"]) == 1


def test_cli_rejects_bad_dates(root: Path) -> None:
    with pytest.raises(SystemExit):
        main(["search", "x", "--after", "2026-9"])
