"""T13: CLI timestamps are UTC and must say so (a run at 23:33 IST printed as 18:03)."""

from __future__ import annotations

import pytest
from conftest import make_event, make_run_record
from typer.testing import CliRunner

from argus.cli import utc_time
from argus.cli.main import app as cli
from argus.storage import save_run


@pytest.mark.unit
def test_utc_time_labels_the_zone():
    assert utc_time("2026-11-28T18:03:13.196699+00:00") == "2026-11-28  18:03 UTC"
    assert utc_time(None) == ""


def _saved():
    record = make_run_record(events=[make_event("a")], run_id="r-utc")
    record.started_at = "2026-11-28T18:03:13.196699+00:00"
    save_run(record)


@pytest.mark.unit
def test_show_labels_utc():
    _saved()
    assert "18:03 UTC" in CliRunner().invoke(cli, ["show", "r-utc"]).output


@pytest.mark.unit
def test_list_labels_the_column_utc():
    _saved()
    out = CliRunner().invoke(cli, ["list"]).output
    assert "(UTC)" in out and "18:03" in out
