"""Spike 1: the fat-trace recorder grades a run with no engine wrap.

Definition of done from the pivot brief §10: a demo graph whose node returns an
empty update fails the build, without `patcher.patch_graph`.
"""

from __future__ import annotations

import operator
from typing import Annotated, TypedDict
from uuid import uuid4

import pytest

from argus.check import evaluate_run
from argus.recorder import ArgusRecorder, IncompleteTraceError
from argus.storage import list_runs, load_run

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langchain_core.language_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.runnables import RunnableConfig, RunnableLambda  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402


class _S(TypedDict, total=False):
    query: str
    docs: list
    summary: str
    answer: str


def _build_app(summarize_returns: dict):
    def search(state: _S) -> dict:
        return {"docs": ["doc-1", "doc-2"]}

    def summarize(state: _S) -> dict:
        return dict(summarize_returns)

    def answer(state: _S) -> dict:
        return {"answer": f"answer from {state.get('summary', '(nothing)')}"}

    g = StateGraph(_S)
    g.add_node("search", search)
    g.add_node("summarize", summarize)
    g.add_node("answer", answer)
    g.add_edge(START, "search")
    g.add_edge("search", "summarize")
    g.add_edge("summarize", "answer")
    g.add_edge("answer", END)
    return g.compile()


def _no_patching(monkeypatch):
    """Any use of the old wrap path is a hard failure for this branch."""

    def _boom(*a, **k):
        raise AssertionError("patch_graph was called — the recorder must not wrap the engine")

    monkeypatch.setattr("argus.patcher.patch_graph", _boom)


@pytest.mark.integration
def test_empty_update_fails_the_gate_without_patch_graph(monkeypatch):
    """The proof: a silent no-op fails `argus check`, blamed on its own node."""
    _no_patching(monkeypatch)

    app = _build_app({})
    recorder = ArgusRecorder()
    monitored = recorder.attach(app)

    result = monitored.invoke({"query": "q"})
    assert result["answer"], "the graph itself succeeded — that is the point"

    record = load_run(recorder.session.run_id)
    verdict = evaluate_run(record)

    assert verdict.passed is False
    assert "summarize" in verdict.failing_nodes
    assert "answer" not in verdict.failing_nodes, "blame belongs to the origin, not the victim"

    empty = [f for f in record.findings if f.type == "empty_output"]
    assert empty and empty[0].node == "summarize"
    assert empty[0].severity == "critical"


@pytest.mark.integration
def test_recorder_does_not_rebind_runtime_methods(monkeypatch):
    """The old path rebinds invoke/stream/batch on the compiled app. This one must not."""
    _no_patching(monkeypatch)

    app = _build_app({})
    before = {m: getattr(app, m) for m in ("invoke", "ainvoke", "stream", "astream", "batch")}

    ArgusRecorder().attach(app)

    for name, original in before.items():
        assert getattr(app, name) == original, f"{name} was rebound on the compiled app"
    assert not hasattr(app, "_argus_auto_persist")


@pytest.mark.integration
def test_the_update_is_recorded_not_the_merged_state(monkeypatch):
    """Fat, not skinny: the step's own return value survives, unmerged.

    This is the single assertion that catches a regression to storing "state
    after" — where `{}` would look like a state still full of `docs`.
    """
    _no_patching(monkeypatch)

    recorder = ArgusRecorder()
    recorder.attach(_build_app({})).invoke({"query": "q"})

    steps = {s.node_name: s for s in load_run(recorder.session.run_id).steps}

    assert steps["summarize"].output_dict == {}, "the update was merged away"
    assert steps["summarize"].input_state.get("docs") == ["doc-1", "doc-2"]
    assert steps["search"].output_dict == {"docs": ["doc-1", "doc-2"]}


@pytest.mark.integration
def test_a_real_update_stays_clean(monkeypatch):
    """Guards against a recorder that simply fails everything."""
    _no_patching(monkeypatch)

    recorder = ArgusRecorder()
    recorder.attach(_build_app({"summary": "a real summary of doc-1 and doc-2"})).invoke(
        {"query": "q"}
    )

    record = load_run(recorder.session.run_id)
    assert record.overall_status == "clean"
    assert evaluate_run(record).passed is True


@pytest.mark.integration
def test_contextual_reasons_accumulate_on_the_same_origin(monkeypatch):
    """Every missing field should keep its explanation on the blamed step."""
    _no_patching(monkeypatch)

    g = StateGraph(_S)
    g.add_node("prepare", lambda state: {"query": "prepared"})
    g.add_node(
        "answer",
        lambda state: {"answer": f"{state.get('docs')} {state.get('summary')}"},
    )
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "answer")
    g.add_edge("answer", END)

    recorder = ArgusRecorder(
        consumers={"docs": ["answer"], "summary": ["answer"]},
        semantic_judge=False,
    )
    recorder.attach(g.compile()).invoke({})

    record = load_run(recorder.session.run_id)
    origin = next(step for step in record.steps if step.node_name == "prepare")

    assert origin.inspection is not None
    assert set(origin.inspection.missing_fields) == {"docs", "summary"}
    assert "`docs`" in origin.inspection.message
    assert "`summary`" in origin.inspection.message


@pytest.mark.integration
def test_contextual_reason_preserves_existing_tool_message(monkeypatch):
    """Contextual blame should append without erasing an existing tool failure.

    `prepare` swallows an upstream error into an `error` key and never writes
    `docs`, which `answer` is declared to read. Two layers land on one step: the
    tool scan authors the message first, contextual appends to it.

    The origin has to return a *non-empty* update for this to be reachable at
    all. `contextual` deliberately stays quiet when the step it would blame
    returned `{}`, deferring to `empty_output` so one no-op is not reported
    twice — so an empty update yields the tool message alone and nothing to
    append.
    """
    _no_patching(monkeypatch)

    g = StateGraph(_S)
    g.add_node("prepare", lambda state: {"error": "upstream exploded"})
    g.add_node("answer", lambda state: {"answer": f"{state.get('docs')}"})
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "answer")
    g.add_edge("answer", END)

    recorder = ArgusRecorder(
        consumers={"docs": ["answer"]},
        semantic_judge=False,
    )
    recorder.attach(g.compile()).invoke({})

    record = load_run(recorder.session.run_id)
    origin = next(step for step in record.steps if step.node_name == "prepare")

    assert origin.inspection is not None
    assert any(
        failure.failure_type == "error_response" for failure in origin.inspection.tool_failures
    )
    message = origin.inspection.message
    assert 'Tool failures: error_response on "error"' in message, (
        f"the tool layer's own message was lost: {message!r}"
    )
    assert "`docs`" in message, f"the contextual reason was not appended: {message!r}"
    assert message.index("Tool failures:") < message.index("`docs`")


@pytest.mark.integration
def test_parallel_fan_out_records_every_branch(monkeypatch):
    """Branches run on separate threads — each still gets its own step and its own update."""
    _no_patching(monkeypatch)

    def start(state: _S) -> dict:
        return {"docs": ["d"]}

    def join(state: _S) -> dict:
        return {"answer": "joined"}

    g = StateGraph(_S)
    g.add_node("start", start)
    g.add_node("left", lambda s: {"summary": "left"})
    g.add_node("right", lambda s: {})  # only this branch is silent
    g.add_node("join", join)
    g.add_edge(START, "start")
    g.add_edge("start", "left")
    g.add_edge("start", "right")
    g.add_edge("left", "join")
    g.add_edge("right", "join")
    g.add_edge("join", END)

    recorder = ArgusRecorder()
    recorder.attach(g.compile()).invoke({"query": "q"})

    record = load_run(recorder.session.run_id)
    steps = {s.node_name: s for s in record.steps}
    assert set(steps) == {"start", "left", "right", "join"}
    assert steps["right"].output_dict == {}
    assert steps["left"].output_dict == {"summary": "left"}

    blamed = {f.node for f in record.findings if f.type == "empty_output"}
    assert blamed == {"right"}


@pytest.mark.integration
def test_a_crash_is_recorded_and_fails_the_gate(monkeypatch):
    """The error path: on_chain_error still closes the step and grades the run."""
    _no_patching(monkeypatch)

    def boom(state: _S) -> dict:
        raise KeyError("summary")

    g = StateGraph(_S)
    g.add_node("search", lambda s: {"docs": ["d"]})
    g.add_node("boom", boom)
    g.add_edge(START, "search")
    g.add_edge("search", "boom")
    g.add_edge("boom", END)

    recorder = ArgusRecorder()
    with pytest.raises(KeyError):
        recorder.attach(g.compile()).invoke({"query": "q"})

    record = load_run(recorder.session.run_id)
    assert record.overall_status == "crashed"
    assert evaluate_run(record).passed is False

    steps = {s.node_name: s for s in record.steps}
    assert steps["boom"].status == "crashed", "the crash is still recorded where it happened"

    # …but the blame is not. The KeyError names `summary`, and `search` ran
    # before it without writing that field, so `search` is the origin and the
    # first failing step. Naming `boom` here would be blaming the victim — see
    # `inspector.crash_origins` / `session._blame_crash_origins`.
    assert record.first_failure_step == "search"
    assert "search" in evaluate_run(record).failing_nodes


@pytest.mark.integration
def test_reducers_are_read_off_the_graph(monkeypatch):
    """`Annotated[list, operator.add]` must accumulate, not overwrite.

    Without the reducer the state successors are graded against is wrong: the
    second branch's write looks like it replaced the first branch's.
    """
    _no_patching(monkeypatch)

    class _R(TypedDict, total=False):
        query: str
        docs: Annotated[list, operator.add]

    g = StateGraph(_R)
    g.add_node("start", lambda s: {"docs": ["seed"]})
    g.add_node("left", lambda s: {"docs": ["from-left"]})
    g.add_node("right", lambda s: {"docs": ["from-right"]})
    g.add_edge(START, "start")
    g.add_edge("start", "left")
    g.add_edge("start", "right")
    g.add_edge("left", END)
    g.add_edge("right", END)

    recorder = ArgusRecorder()
    recorder.attach(g.compile()).invoke({"query": "q"})

    assert recorder.session.reducer_fields == {"docs": operator.add}
    assert load_run(recorder.session.run_id).overall_status == "clean"


@pytest.mark.integration
def test_replay_refuses_a_trace_run_loudly(monkeypatch):
    """A recorder run has no node refs. Saying nothing and exiting 0 is worse than failing."""
    _no_patching(monkeypatch)

    from typer.testing import CliRunner

    from argus.cli.main import app as cli

    recorder = ArgusRecorder()
    recorder.attach(_build_app({})).invoke({"query": "q"})

    result = CliRunner().invoke(cli, ["replay", recorder.session.run_id, "summarize"])

    assert result.exit_code == 1
    assert "argus check" in result.stdout, "it must point at the path that does work"


@pytest.mark.unit
def test_an_empty_trace_refuses_to_grade():
    """Brief §4: an incomplete recording is never 'no findings, so it passed'."""
    recorder = ArgusRecorder()
    recorder.attach(_build_app({}))

    with pytest.raises(IncompleteTraceError):
        recorder._finish(recorder._new_session(), uuid4())

    # and it must not leave a "clean" run behind for the gate to pass on
    assert not list_runs()


@pytest.mark.unit
def test_invoking_before_attach_is_an_error():
    with pytest.raises(RuntimeError, match="attach"):
        ArgusRecorder()._require_attached()


@pytest.mark.integration
def test_a_conditional_node_is_recorded_once(tmp_path, monkeypatch):
    """LangGraph runs the branch condition as a child chain of the node itself.

    It carries the same `langgraph_node`, so it used to be recorded as a second
    step for that node — a duplicate row labelled `retried`, filed *before* the
    real one, whose input_state is the state the real row had not written yet.
    """
    monkeypatch.chdir(tmp_path)

    class _S(TypedDict, total=False):
        route: str
        picked: str

    g = StateGraph(_S)
    g.add_node("router", lambda s: {"route": "left"})
    g.add_node("left", lambda s: {"picked": "L"})
    g.add_node("right", lambda s: {"picked": "R"})
    g.add_edge(START, "router")
    g.add_conditional_edges("router", lambda s: s["route"], {"left": "left", "right": "right"})
    g.add_edge("left", END)
    g.add_edge("right", END)

    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(g.compile()).invoke({})

    ran = [e for e in recorder.session._events if e.status != "skipped"]
    assert [e.node_name for e in ran] == ["router", "left"]
    router = ran[0]
    assert router.status == "pass", "the node never retried"
    assert router.output_dict == {"route": "left"}
    assert "route" not in router.input_state, "input must predate the node's own update"


@pytest.mark.unit
def test_a_node_with_no_enclosing_run_refuses_rather_than_vanishing():
    """The floor #87 asked for: never drop a node span in silence.

    A `langgraph_node` callback is normally a child of the graph's own chain,
    which is what `_adopt_graph_run` adopts when that chain came from an outer
    framework we never saw. With no parent at all there is nothing to attribute
    it to — and dropping it is exactly how a run recorded nothing and reported
    nothing.
    """
    recorder = ArgusRecorder()
    recorder.attach(_build_app({"a": "x"}))

    with pytest.raises(IncompleteTraceError, match="no enclosing graph run"):
        recorder.on_chain_start(
            {"name": "n1"},
            {},
            run_id=uuid4(),
            parent_run_id=None,
            metadata={"langgraph_node": "n1"},
        )


class _Scripted(BaseChatModel):
    """A chat model with fixed text, usage and finish reason: no provider, no key."""

    text: str
    output_tokens: int
    finish_reason: str

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        message = AIMessage(
            content=self.text,
            usage_metadata={
                "input_tokens": 10,
                "output_tokens": self.output_tokens,
                "total_tokens": 10 + self.output_tokens,
            },
            response_metadata={"model_name": "scripted", "finish_reason": self.finish_reason},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


class _L(TypedDict, total=False):
    query: str
    notes: str
    reply: str


@pytest.mark.integration
def test_llm_calls_are_counted_and_a_truncated_one_warns(monkeypatch):
    """Usage comes off on_llm_end: neither node's update carries any."""
    _no_patching(monkeypatch)
    short = _Scripted(text="three points", output_tokens=10, finish_reason="stop")
    cut = _Scripted(text="The first point is", output_tokens=30, finish_reason="length")

    def outline(state: _L, config: RunnableConfig) -> dict:
        return {"notes": short.invoke(state["query"], config=config).content}

    def write(state: _L, config: RunnableConfig) -> dict:
        # Inside a chain, so the call's parent is not the node step itself.
        chain = RunnableLambda(lambda text: text) | cut
        return {"reply": chain.invoke(state["notes"], config=config).content}

    g = StateGraph(_L)
    g.add_node("outline", outline)
    g.add_node("write", write)
    g.add_edge(START, "outline")
    g.add_edge("outline", "write")
    g.add_edge("write", END)

    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(g.compile()).invoke({"query": "q"})

    record = load_run(recorder.session.run_id)
    assert record.total_tokens == 60
    truncated = [f for f in record.findings if f.type == "truncated_llm_output"]
    assert [(f.node, f.severity) for f in truncated] == [("write", "warning")]
    assert evaluate_run(record).passed, "a cut-off answer warns; it does not fail the build"


@pytest.mark.integration
def test_finish_does_not_write_argus_run_id_into_the_environment(monkeypatch):
    """#90: concurrent / .batch() finishes must not overwrite a process-global pointer.

    Bare ``argus check`` uses ``last`` (storage). ``ARGUS_RUN_ID`` stays opt-in
    for CI scripts that set it themselves.
    """
    import os

    monkeypatch.delenv("ARGUS_RUN_ID", raising=False)
    _no_patching(monkeypatch)

    recorder = ArgusRecorder(semantic_judge=False)
    bound = recorder.attach(_build_app({"summary": "ok", "answer": "ok"}))
    bound.invoke({"query": "a"})
    first = recorder.run_ids[-1]
    bound.invoke({"query": "b"})
    second = recorder.run_ids[-1]

    assert first != second
    assert len(recorder.run_ids) == 2
    assert "ARGUS_RUN_ID" not in os.environ

    # Both runs remain loadable by id; newest-file ``last`` is not the only path.
    assert load_run(first).run_id == first
    assert load_run(second).run_id == second


@pytest.mark.unit
def test_tool_inside_inner_chain_parents_to_the_node_step():
    """F-29: a tool invoked under an inner chain run (parented to the chain's
    run id, not the node's) must land in the node step's tool_calls — the
    exact-key pop at _close_step used to orphan those calls, so live
    steps[].tool_capture stayed empty under langgraph 1.x."""
    recorder = ArgusRecorder()
    recorder.attach(_build_app({}))  # any compiled app — attach required

    graph_run, node_run, chain_run, tool_run = uuid4(), uuid4(), uuid4(), uuid4()
    recorder.on_chain_start(None, {}, run_id=graph_run)  # run boundary
    recorder.on_chain_start(
        None,
        {},
        run_id=node_run,
        parent_run_id=graph_run,
        metadata={"langgraph_node": "n1"},
    )
    recorder.on_chain_start(None, {}, run_id=chain_run, parent_run_id=node_run)  # inner sequence
    recorder.on_tool_start({"name": "fetch"}, "{}", run_id=tool_run, parent_run_id=chain_run)
    recorder.on_tool_end("ok", run_id=tool_run)
    recorder.on_chain_end({}, run_id=chain_run)
    recorder.on_chain_end({"out": 1}, run_id=node_run)
    recorder.on_chain_end({}, run_id=graph_run)

    steps = [e for e in recorder.session._events if e.node_name == "n1"]
    assert len(steps) == 1
    tools = steps[0].tool_calls
    assert len(tools) == 1
    assert tools[0]["name"] == "fetch"
    assert tools[0]["output"] == "ok"


@pytest.mark.unit
def test_a_tool_message_is_recorded_as_the_tools_value():
    """ToolNode / create_react_agent call a tool with a tool call, so `on_tool_end`
    gets a ToolMessage with the value JSON-encoded in `content`. A direct call gets
    the bare value. Both must record the same output, or the tool rules skip it."""
    from langchain_core.messages import ToolMessage

    recorder = ArgusRecorder()
    recorder.attach(_build_app({}))
    graph_run, node_run = uuid4(), uuid4()
    recorder.on_chain_start(None, {}, run_id=graph_run)
    recorder.on_chain_start(
        None, {}, run_id=node_run, parent_run_id=graph_run, metadata={"langgraph_node": "n1"}
    )
    contents = {
        '{"status": "declined"}': {"status": "declined"},
        '[{"id": 1}]': [{"id": 1}],
        "Order A-1 shipped.": "Order A-1 shipped.",
    }
    for content in contents:
        tool_run = uuid4()
        recorder.on_tool_start({"name": "t"}, "{}", run_id=tool_run, parent_run_id=node_run)
        recorder.on_tool_end(ToolMessage(content, tool_call_id="c1", name="t"), run_id=tool_run)
    recorder.on_chain_end({"out": 1}, run_id=node_run)
    recorder.on_chain_end({}, run_id=graph_run)

    step = next(e for e in recorder.session._events if e.node_name == "n1")
    assert [t["output"] for t in step.tool_calls] == list(contents.values())


@pytest.mark.unit
def test_tool_at_graph_level_keeps_raw_parent_key():
    """No pending ancestor (tool outside any node): old keying preserved."""
    recorder = ArgusRecorder()
    recorder.attach(_build_app({}))

    graph_run, tool_run = uuid4(), uuid4()
    recorder.on_chain_start(None, {}, run_id=graph_run)
    recorder.on_tool_start({"name": "t"}, "{}", run_id=tool_run, parent_run_id=graph_run)
    assert recorder._tools[graph_run][0]["name"] == "t"
    # Closing the bare run boundary grades an empty trace (no node steps) —
    # IncompleteTraceError is expected. The ``finally`` in ``_finish`` still
    # clears the report_tool_call registry so this unit stub does not leak a
    # current-recorder into later tests.
    with pytest.raises(IncompleteTraceError):
        recorder.on_chain_end({}, run_id=graph_run)


_BOOKKEEPING = (
    "_root_of",
    "_node_of",
    "_parent_of",
    "_pending",
    "_tools",
    "_tool_owner",
    "_tool_root",
    "_llm",
    "_routes",
    "_roots",
)


def _leftovers(recorder):
    return {name: len(getattr(recorder, name)) for name in _BOOKKEEPING if getattr(recorder, name)}


def _orphaned_run(recorder, *, tool_ends: bool, step_ends: bool):
    """One run through the callbacks, optionally losing a tool's or a step's end."""
    graph_run, node_run, tool_run = uuid4(), uuid4(), uuid4()
    recorder.on_chain_start(None, {}, run_id=graph_run)
    recorder.on_chain_start(
        None,
        {"query": "q"},
        run_id=node_run,
        parent_run_id=graph_run,
        metadata={"langgraph_node": "search"},
    )
    recorder.on_tool_start({"name": "fetch"}, "{}", run_id=tool_run, parent_run_id=node_run)
    if tool_ends:
        recorder.on_tool_end("ok", run_id=tool_run)
    if step_ends:
        recorder.on_chain_end({"docs": ["d"]}, run_id=node_run)
    try:
        recorder.on_chain_end({}, run_id=graph_run)
    except IncompleteTraceError:
        pass


@pytest.mark.unit
def test_a_run_leaves_no_bookkeeping_behind_however_it_ends():
    """#92: a lost tool or step end used to keep its entries — and the step's
    full input snapshot — alive for the life of a served app."""
    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(_build_app({}))

    _orphaned_run(recorder, tool_ends=False, step_ends=True)
    assert _leftovers(recorder) == {}, "a tool whose end never arrived"

    _orphaned_run(recorder, tool_ends=True, step_ends=False)
    assert _leftovers(recorder) == {}, "a step whose end never arrived (run refused)"

    for _ in range(3):
        recorder.attach(_build_app({"summary": "a real summary"})).invoke({"query": "q"})
    assert _leftovers(recorder) == {}, "clean runs through one attach"


@pytest.mark.unit
def test_close_step_does_not_hold_recorder_or_session_lock_across_grading(monkeypatch):
    """#91: neither recorder._lock nor session._lock may be held while a step
    is graded inside on_node_end, so parallel fan-out branches and concurrent
    `.batch()` callbacks do not serialize behind step inspection or sync LLM calls."""
    import threading

    import argus.session as session_mod

    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(_build_app({}))

    graph_run, node_a, node_b = uuid4(), uuid4(), uuid4()
    recorder.on_chain_start(None, {"query": "q"}, run_id=graph_run)
    recorder.on_chain_start(
        None, {"query": "q"}, run_id=node_a, parent_run_id=graph_run,
        metadata={"langgraph_node": "search"},
    )
    recorder.on_chain_start(
        None, {"query": "q"}, run_id=node_b, parent_run_id=graph_run,
        metadata={"langgraph_node": "summarize"},
    )

    entered = threading.Event()
    proceed = threading.Event()
    lock_states: dict[str, bool] = {}
    real_inspect = session_mod.inspect_transition

    def slow_inspect(*args, **kwargs):
        if kwargs.get("current_node") == "search" and not entered.is_set():
            lock_states["recorder_locked"] = recorder._lock.locked()
            lock_states["session_locked"] = recorder.session._lock.locked()
            entered.set()
            assert proceed.wait(timeout=5.0), "sibling callback blocked on lock"
        return real_inspect(*args, **kwargs)

    monkeypatch.setattr(session_mod, "inspect_transition", slow_inspect)

    t = threading.Thread(
        target=recorder.on_chain_end,
        args=({"docs": ["a"]},),
        kwargs={"run_id": node_a},
    )
    t.start()
    assert entered.wait(timeout=5.0)
    # While node_a is mid-grade inside inspect_transition, another thread can
    # record a tool callback AND finish grading node_b without blocking.
    tool_run = uuid4()
    recorder.on_tool_start({"name": "fetch"}, "{}", run_id=tool_run, parent_run_id=node_b)
    recorder.on_tool_end("ok", run_id=tool_run)
    recorder.on_chain_end({"summary": "valid summary"}, run_id=node_b)
    proceed.set()
    t.join(timeout=5.0)

    recorder.on_chain_end({"answer": "done"}, run_id=graph_run)

    assert lock_states == {"recorder_locked": False, "session_locked": False}
    assert [e.step_index for e in recorder.session._events] == [0, 1]
    summarize = next(e for e in recorder.session._events if e.node_name == "summarize")
    assert [c.get("name") for c in summarize.tool_calls] == ["fetch"]


_SUMMARY_BASELINE = {
    "version": 2,
    "nodes": {"summarize": {"keys": ["summary"], "types": {}, "paths": {}, "lens": {}}},
}


def _lost_summary(agent: str, **kw) -> list[str]:
    """Run the demo graph with `summarize` dropping its key; the baseline rule names it."""
    recorder = ArgusRecorder(semantic_judge=False, agent=agent, **kw)
    recorder.attach(_build_app({"note": "x"})).invoke({"query": "q"})
    return [
        f.node
        for f in load_run(recorder.session.run_id).findings
        if f.type == "missing_output_key"
    ]


def _write_baseline(name: str, text: str) -> None:
    from pathlib import Path

    (Path(".argus/baselines")).mkdir(parents=True, exist_ok=True)
    Path(f".argus/baselines/{name}.json").write_text(text)


@pytest.mark.integration
def test_the_agents_baseline_file_is_loaded_when_none_is_passed(monkeypatch):
    import json

    _no_patching(monkeypatch)
    assert _lost_summary("demo") == []
    _write_baseline("demo", json.dumps(_SUMMARY_BASELINE))
    assert _lost_summary("demo") == ["summarize"]
    assert (
        _lost_summary("demo", baseline={"version": 2, "nodes": {}}) == []
    )  # an explicit one wins


@pytest.mark.integration
@pytest.mark.parametrize("text", ["{not json", "[]", '{"nodes": []}'])
def test_a_broken_baseline_file_is_ignored_with_a_warning(monkeypatch, caplog, text):
    _no_patching(monkeypatch)
    _write_baseline("demo", text)
    assert _lost_summary("demo") == []
    assert "baseline" in caplog.text


@pytest.mark.integration
def test_an_agent_name_that_is_not_a_plain_filename_reads_no_file(monkeypatch):
    import json
    from pathlib import Path

    _no_patching(monkeypatch)
    Path("outside.json").write_text(json.dumps(_SUMMARY_BASELINE))
    Path(".argus/baselines").mkdir(parents=True)
    assert _lost_summary("../../outside") == []


@pytest.mark.integration
def test_a_baseline_file_nested_too_deep_to_parse_is_ignored(monkeypatch, caplog):
    _no_patching(monkeypatch)
    _write_baseline("demo", "[" * 200_000)
    assert _lost_summary("demo") == []
    assert "baseline" in caplog.text
