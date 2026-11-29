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


def _crafted(findings, outputs, edges):
    """A saved run whose only critical findings are the given empty_result ones."""
    from conftest import make_event, make_run_record

    from argus.models import Finding
    from argus.storage import save_run

    events = [make_event(n, output=o, step_index=i) for i, (n, o) in enumerate(outputs.items())]
    record = make_run_record(events=events, edges=edges, status="silent_failure", run_id="h1")
    record.findings = [
        Finding(
            id=f"f{i}",
            node=n,
            type="empty_result",
            severity="critical",
            reason="r",
            source="inspector",
            field_path=fp,
        )
        for i, (n, fp) in enumerate(findings)
    ]
    save_run(record)
    return record


@pytest.mark.unit
def test_no_hint_for_a_tool_path_or_an_empty_ai_message():
    """Bugbot on #222: `searchtool.hits` is a tool path, not a state field, and an
    empty AI message is an empty_result that allow_empty cannot clear."""
    record = _crafted(
        [("search", "searchtool.hits"), ("write", "messages[0].content")],
        {"search": {"documents": ["a"]}, "write": {"messages": [{"content": ""}]}},
        {"search": ["write"], "write": []},
    )
    assert "allow_empty" not in _show(record)


@pytest.mark.unit
def test_each_field_gets_its_own_writers_readers():
    record = _crafted(
        [("search", "documents"), ("lookup", "hits")],
        {"search": {"documents": []}, "lookup": {"hits": []}},
        {"search": ["write"], "lookup": ["rank"], "write": [], "rank": []},
    )
    shown = _show(record)
    assert '"documents": {"readers": [\'write\']' in shown
    assert '"hits": {"readers": [\'rank\']' in shown


@pytest.mark.unit
def test_a_tool_payload_beside_a_real_empty_field_keeps_the_hint():
    """Bugbot on #222: `documents: []` plus the tool's own `searchtool.hits` is the
    common retrieve shape; allow_empty on documents clears both (#129)."""
    record = _crafted(
        [("search", "documents"), ("search", "searchtool.hits")],
        {"search": {"documents": []}, "write": {"answer": "none"}},
        {"search": ["write"], "write": []},
    )
    assert "\"documents\": {\"readers\": ['write']" in _show(record)
