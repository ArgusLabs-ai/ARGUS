"""T7: a field the state schema declares as a list (or number) written as a string.

F03: `search` returned `documents=json.dumps([...])` and `count="2"` against
`documents: List[str]`, `count: int`. Only `json_in_string` (warning) fired and
the run passed. The schema is the contract; breaking it is critical on the writer.
"""

from __future__ import annotations

import json
import operator
from typing import Annotated, List, Optional, TypedDict  # noqa: UP035 — users write List

import pytest

from argus.check import evaluate_run
from argus.recorder import ArgusRecorder, _field_kinds
from argus.storage import load_run

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402


class _RAG(TypedDict, total=False):
    query: str
    documents: list[str]
    summary: str
    count: int


def _grade(search_returns: dict):
    def search(s: _RAG) -> dict:
        return dict(search_returns)

    def summarize(s: _RAG) -> dict:
        return {"summary": f"{len(s['documents'])} chars of docs"}

    g = StateGraph(_RAG)
    g.add_node("search", search)
    g.add_node("summarize", summarize)
    g.add_edge(START, "search")
    g.add_edge("search", "summarize")
    g.add_edge("summarize", END)
    recorder = ArgusRecorder()
    recorder.attach(g.compile()).invoke({"query": "q"})
    record = load_run(recorder.run_ids[-1])
    return record, evaluate_run(record)


@pytest.mark.integration
def test_f03_list_written_as_json_string_fails_on_the_writer():
    record, verdict = _grade({"documents": json.dumps(["doc a", "doc b"]), "count": "2"})
    assert not verdict.passed
    assert verdict.failing_nodes == ("search",)
    assert any(f.type == "type_drift" and f.node == "search" for f in record.findings)


@pytest.mark.integration
def test_the_declared_types_pass():
    _record, verdict = _grade({"documents": ["doc a", "doc b"], "count": 2})
    assert verdict.passed, verdict.reasons


@pytest.mark.integration
def test_a_string_field_holding_json_is_not_a_type_break():
    """`summary: str` that happens to contain `{...}` stays the json_in_string warning."""
    record, verdict = _grade({"documents": ["a"], "count": 1, "summary": '{"k": 1}'})
    assert verdict.passed, verdict.reasons


@pytest.mark.unit
def test_field_kinds_reads_only_plain_non_string_types():
    class S(TypedDict, total=False):
        a: str
        b: List[str]  # noqa: UP006 — typing.List, as user code writes it
        c: int
        d: Optional[list]
        e: Annotated[list, operator.add]
        f: dict

    g = StateGraph(S)
    g.add_node("n", lambda s: {})
    g.add_edge(START, "n")
    g.add_edge("n", END)
    assert _field_kinds(g.compile()) == {"b": "list", "c": "int", "e": "list", "f": "dict"}
