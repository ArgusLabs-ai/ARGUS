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


@pytest.mark.unit
def test_show_labels_a_replay_and_chains_a_resume():
    """Bugbot on #216: every parent_run_id went to the interrupt-chain view, so a
    replay never showed `replay of`. A HITL resume keeps the chain view."""
    from conftest import make_event, make_run_record

    from argus.storage import save_run

    paused = make_run_record(
        events=[make_event("approve", status="interrupted")], status="interrupted", run_id="p1"
    )
    save_run(paused)
    resumed = make_run_record(events=[make_event("send")], run_id="r1")
    resumed.parent_run_id = "p1"
    save_run(resumed)
    replay = make_run_record(events=[make_event("send")], run_id="x1")
    replay.parent_run_id, replay.replay_from_step = "p1", "send"
    save_run(replay)

    assert "human interrupt" in CliRunner().invoke(cli, ["show", "r1"]).output
    out = CliRunner().invoke(cli, ["show", "x1"]).output
    assert "replay of" in out and "human interrupt" not in out
