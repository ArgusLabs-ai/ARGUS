"""T18: a node that returned `{}` (no tool involved) is not a "tool failure" on `_output`.

The detection was right; the words were not. First-run users saw `empty_output on
_output` and a `tool failure` tag on a node that called no tool.
"""

from __future__ import annotations

from typing import TypedDict

import pytest
from typer.testing import CliRunner

from argus.check import evaluate_run
from argus.cli.main import app as cli
from argus.findings import format_run_finding
from argus.recorder import ArgusRecorder
from argus.storage import load_run

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402


class _S(TypedDict, total=False):
    query: str
    docs: list
    answer: str


@pytest.mark.integration
def test_empty_update_wording_names_the_node_not_a_tool():
    def search(s: _S) -> dict:
        return {}

    def answer(s: _S) -> dict:
        return {"answer": "x"}

    g = StateGraph(_S)
    g.add_node("search", search)
    g.add_node("answer", answer)
    g.add_edge(START, "search")
    g.add_edge("search", "answer")
    g.add_edge("answer", END)
    recorder = ArgusRecorder()
    recorder.attach(g.compile()).invoke({"query": "q"})
    record = load_run(recorder.run_ids[-1])

    assert evaluate_run(record).passed is False
    headline = format_run_finding(record)
    assert "on _output" not in headline and "tool" not in headline.lower()
    assert "empty_output" in headline

    shown = CliRunner().invoke(cli, ["show", record.run_id]).output
    assert '"_output"' not in shown and "on _output" not in shown
    assert "tool failure" not in shown.lower()
    assert "empty state update" in shown
