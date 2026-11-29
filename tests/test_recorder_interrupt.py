"""A human-in-the-loop pause under ArgusRecorder is `interrupted`, not `crashed`.

LangGraph's `interrupt()` raises `GraphInterrupt` inside the node; the recorder
used to file that as the step's exception, so every HITL graph failed CI. The
resumed half must be linked to the paused run through the checkpointer thread.
"""

from __future__ import annotations

from typing import TypedDict

import pytest

from argus.check import evaluate_run
from argus.recorder import ArgusRecorder
from argus.storage import load_run

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402


class _S(TypedDict, total=False):
    request: str
    draft: str
    approved: bool
    sent: str


def _hitl_graph():
    def draft(s: _S) -> dict:
        return {"draft": f"Refund approved for {s['request']}"}

    def approve(s: _S) -> dict:
        ans = interrupt({"draft": s["draft"]})
        return {"approved": ans == "yes"}

    def send(s: _S) -> dict:
        return {"sent": "sent" if s["approved"] else "not sent"}

    g = StateGraph(_S)
    for name, fn in (("draft", draft), ("approve", approve), ("send", send)):
        g.add_node(name, fn)
    g.add_edge(START, "draft")
    g.add_edge("draft", "approve")
    g.add_edge("approve", "send")
    g.add_edge("send", END)
    return g.compile(checkpointer=InMemorySaver())


@pytest.mark.integration
def test_hitl_pause_is_interrupted_and_resume_is_linked():
    recorder = ArgusRecorder()
    app = recorder.attach(_hitl_graph())
    cfg = {"configurable": {"thread_id": "t-42"}}

    app.invoke({"request": "order 77"}, cfg)
    paused = load_run(recorder.run_ids[-1])

    assert paused.overall_status == "interrupted"
    assert paused.interrupted is True
    assert paused.interrupt_node == "approve"
    assert paused.complete is False and paused.end_reason == "interrupted"
    assert evaluate_run(paused).passed, "a HITL pause must not fail argus check"

    out = app.invoke(Command(resume="yes"), cfg)
    assert out["sent"] == "sent"
    resumed = load_run(recorder.run_ids[-1])

    assert resumed.run_id != paused.run_id
    assert resumed.overall_status == "clean"
    assert resumed.parent_run_id == paused.run_id
    assert [s.node_name for s in resumed.steps] == ["approve", "send"]


@pytest.mark.integration
def test_fresh_run_on_another_thread_is_not_linked():
    recorder = ArgusRecorder()
    app = recorder.attach(_hitl_graph())
    app.invoke({"request": "a"}, {"configurable": {"thread_id": "t-1"}})
    app.invoke({"request": "b"}, {"configurable": {"thread_id": "t-2"}})

    assert load_run(recorder.run_ids[-1]).parent_run_id is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "before",
    [
        {"status": "pass", "inspection": "silent"},
        {"status": "degraded_input", "inspection": None},
    ],
)
def test_a_failure_before_the_pause_still_fails_the_gate(before):
    from conftest import make_event, make_inspection, make_run_record

    insp = make_inspection(is_silent=True) if before["inspection"] else None
    record = make_run_record(
        events=[
            make_event("draft", status=before["status"], inspection=insp, step_index=0),
            make_event("approve", status="interrupted", step_index=1),
        ],
        status="interrupted",
    )
    assert evaluate_run(record).passed is False


@pytest.mark.integration
def test_a_real_exception_is_still_crashed():
    def boom(s: _S) -> dict:
        raise ValueError("bad input")

    g = StateGraph(_S)
    g.add_node("boom", boom)
    g.add_edge(START, "boom")
    g.add_edge("boom", END)
    recorder = ArgusRecorder()
    with pytest.raises(ValueError):
        recorder.attach(g.compile()).invoke({"request": "x"})

    record = load_run(recorder.run_ids[-1])
    assert record.overall_status == "crashed"
    assert evaluate_run(record).passed is False


@pytest.mark.unit
def test_grading_blame_keeps_the_pause_and_still_fails_the_gate():
    """A rule that blames the paused step must not erase `interrupted` (the resume
    link reads it), and its critical inspection must still fail the gate."""
    from types import SimpleNamespace

    from conftest import make_event, make_run_record

    from argus.grading import _apply_hits, _blame_origins

    for blame in ("hit", "origin"):
        paused = make_event("approve", status="interrupted", step_index=1)
        if blame == "hit":
            _apply_hits(
                [
                    SimpleNamespace(
                        event=paused, evidence="e", failure_type="error_response", field_name="x"
                    )
                ]
            )
        else:
            session = SimpleNamespace(_events=[paused])
            _blame_origins(session, [SimpleNamespace(node="approve", field_path="x", reason="r")])
        assert paused.status == "interrupted"
        record = make_run_record(
            events=[make_event("draft", step_index=0), paused], status="interrupted"
        )
        assert evaluate_run(record).passed is False
