"""T5: an honest empty search (`documents: []`) fails by design until declared.

The default stays (undeclared empty retrieval lists are critical, so a swallowed
tool error still fails). What changes: `argus show` says how to declare an empty
list as a valid answer when that is the only thing failing the run.
"""

from __future__ import annotations

from typing import TypedDict

import pytest
from typer.testing import CliRunner

from argus.check import evaluate_run
from argus.cli.main import app as cli
from argus.recorder import ArgusRecorder
from argus.storage import load_run

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402


class _S(TypedDict, total=False):
    query: str
    documents: list
    answer: str


def _record(search_returns: dict):
    def search(s: _S) -> dict:
        return dict(search_returns)

    def write(s: _S) -> dict:
        return {"answer": "I couldn't find anything about that."}

    g = StateGraph(_S)
    g.add_node("search", search)
    g.add_node("write", write)
    g.add_edge(START, "search")
    g.add_edge("search", "write")
    g.add_edge("write", END)
    recorder = ArgusRecorder()
    recorder.attach(g.compile()).invoke({"query": "q"})
    return load_run(recorder.run_ids[-1])


def _show(record) -> str:
    out = CliRunner(env={"COLUMNS": "200"}).invoke(cli, ["show", record.run_id]).output
    return " ".join(out.split())


@pytest.mark.integration
def test_empty_retrieval_still_fails_and_show_says_how_to_declare_it():
    record = _record({"documents": []})
    assert evaluate_run(record).passed is False  # default unchanged
    shown = _show(record)
    assert "allow_empty" in shown and '"documents"' in shown


@pytest.mark.integration
def test_no_hint_when_something_else_fails_too():
    record = _record({"documents": [], "error": "search backend timed out"})
    assert "allow_empty" not in _show(record)
