"""T15: the watcher records HTTP by default, so a run with no HTTP calls is normal.

It used to log "record_http captured zero HTTP interactions" on every such run,
which reads as a failure to a new user. A direct `record_http()` caller still
gets the warning (tests/test_http_recorder_httpcore.py).
"""

from __future__ import annotations

import pytest
from langgraph.types import Command
from test_recorder_interrupt import _hitl_graph

from argus import ArgusWatcher

pytest.importorskip("langgraph")


@pytest.mark.integration
def test_watcher_run_without_http_does_not_warn(caplog):
    w = ArgusWatcher()
    app = w.attach(_hitl_graph())
    cfg = {"configurable": {"thread_id": "t-q"}}
    with caplog.at_level("WARNING", logger="argus"):
        app.invoke({"request": "order 1"}, cfg)
        w.resume(w.run_id, app, Command(resume="yes"), config=cfg)
    assert not any("zero HTTP interactions" in r.getMessage() for r in caplog.records)
