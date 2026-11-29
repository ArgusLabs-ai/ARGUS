"""T17: a run stopped by LangGraph's recursion limit says so.

F05 (critic never approves, `recursion_limit: 12`) was saved with
`end_reason="exception"`, the same bucket as a `ValueError`. It still fails CI;
the run file and `argus show` now name the cause.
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

from langgraph.errors import GraphRecursionError  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402


class _S(TypedDict, total=False):
    draft: str
    ok: bool


def _loop():
    def write(s: _S) -> dict:
        return {"draft": "v"}

    def critic(s: _S) -> dict:
        return {"ok": False}

    g = StateGraph(_S)
    g.add_node("write", write)
    g.add_node("critic", critic)
    g.add_edge(START, "write")
    g.add_edge("write", "critic")
    g.add_conditional_edges("critic", lambda s: END if s["ok"] else "write", ["write", END])
    return g.compile()


@pytest.mark.integration
def test_recursion_limit_is_named_and_still_fails():
    recorder = ArgusRecorder()
    with pytest.raises(GraphRecursionError):
        recorder.attach(_loop()).invoke({}, {"recursion_limit": 12})
    record = load_run(recorder.run_ids[-1])

    assert record.complete is False
    assert record.end_reason == "recursion_limit"
    assert evaluate_run(record).passed is False

    out = CliRunner().invoke(cli, ["show", record.run_id]).output
    assert "recursion limit" in out
