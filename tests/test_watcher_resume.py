"""`ArgusWatcher.resume()` forwards `config`, and a failed resume is not a clean run (T3).

Without `config` a checkpointer graph cannot find its thread (`thread_id`), so
`invoke` raises before any node runs. That used to leave a run file saying
`overall_status="clean"` with zero steps: a fake green.
"""

from __future__ import annotations

import pytest

from argus.check import evaluate_run
from argus.storage import list_runs, load_run

pytest.importorskip("langgraph")

from langgraph.types import Command  # noqa: E402
from test_recorder_interrupt import _hitl_graph  # noqa: E402

from argus import ArgusWatcher  # noqa: E402


@pytest.mark.integration
def test_resume_forwards_config_and_completes_the_thread():
    w = ArgusWatcher()
    app = w.attach(_hitl_graph())
    cfg = {"configurable": {"thread_id": "t-42"}}
    app.invoke({"request": "order 77"}, cfg)
    rid = w.run_id

    w.resume(rid, app, Command(resume="yes"), config=cfg)

    assert app.get_state(cfg).next == ()
    assert app.get_state(cfg).values["sent"] == "sent"
    resumed = load_run(w.run_id)
    assert resumed.parent_run_id == rid
    assert resumed.overall_status == "clean"


@pytest.mark.integration
def test_resume_without_config_is_not_a_clean_zero_step_run():
    w = ArgusWatcher()
    app = w.attach(_hitl_graph())
    cfg = {"configurable": {"thread_id": "t-43"}}
    app.invoke({"request": "order 78"}, cfg)
    rid = w.run_id

    with pytest.raises(ValueError):
        w.resume(rid, app, Command(resume="yes"))

    children = [load_run(r["run_id"]) for r in list_runs()]
    children = [r for r in children if r.parent_run_id == rid]
    for record in children:
        assert not (record.overall_status == "clean" and not record.steps)
        assert record.complete is False
        assert evaluate_run(record).passed is False


@pytest.mark.integration
def test_resume_rearms_http_recording():
    """The paused run's finalize tore the HTTP recorder down; the resumed half must
    record again (Bugbot on #210)."""
    w = ArgusWatcher()
    app = w.attach(_hitl_graph())
    cfg = {"configurable": {"thread_id": "t-44"}}
    app.invoke({"request": "order 79"}, cfg)
    assert w._http_recorder is None  # torn down by the paused run's finalize
    armed = []
    real = w._rearm_http_recorder
    w._rearm_http_recorder = lambda: (armed.append(True), real())[1]
    w.resume(w.run_id, app, Command(resume="yes"), config=cfg)
    assert armed
