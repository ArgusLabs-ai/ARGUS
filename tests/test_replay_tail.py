"""`argus replay <id> <node> --app ...` continues the graph from that node (#83).

It used to run through the wrap path: the whole graph from START, with earlier
nodes answering from the recording. Now a copy of the caller's graph starts at
the node, and the recorder records it. Each test rebuilds a graph, replays from
the middle and checks what ran and what state the end of the graph saw.
"""

from __future__ import annotations

import operator
from typing import Annotated, TypedDict

import pytest

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, Send  # noqa: E402

from argus.recorder import ArgusRecorder  # noqa: E402
from argus.replay import ReplayEngine  # noqa: E402
from argus.storage import load_run  # noqa: E402


def _keep_both(old: dict | None, new: dict | None) -> dict:
    return {**(old or {}), **(new or {})}


class _S(TypedDict, total=False):
    q: str
    item: str
    log: Annotated[list, operator.add]
    facts: Annotated[dict, _keep_both]


class _Ran:
    """Node factory that remembers which nodes executed and what each one read."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, dict]] = []

    def node(self, name: str, **update):
        def fn(state):
            self.seen.append((name, dict(state)))
            return {"log": [name], **update}

        return fn

    @property
    def names(self) -> list[str]:
        return sorted(n for n, _ in self.seen)

    def read(self, name: str) -> dict:
        return next(s for n, s in self.seen if n == name)


def _replay(build, from_node: str, patch=None, state=None):
    """Record a run, replay it from ``from_node``: (what ran, the new run record)."""
    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(build(_Ran())).invoke(state or {"q": "x"})
    ran = _Ran()
    new_id = ReplayEngine().replay(
        recorder.run_ids[-1], from_node, app_factory=lambda: build(ran), patch=patch
    )
    replayed = load_run(new_id)
    assert replayed.parent_run_id == recorder.run_ids[-1]
    assert replayed.replay_from_step == from_node
    assert replayed.complete
    active = sorted(s.node_name for s in replayed.steps if s.status != "skipped")
    assert active == ran.names, "the record must list exactly what ran"
    return ran, replayed


def _chain(ran: _Ran):
    g = StateGraph(_S)
    for name in "abc":
        g.add_node(name, ran.node(name, facts={name: 1}))
    g.add_edge(START, "a")
    g.add_edge("a", "b")
    g.add_edge("b", "c")
    g.add_edge("c", END)
    return g.compile()


def test_the_tail_runs_and_upstream_does_not():
    ran, _ = _replay(_chain, "b")
    assert ran.names == ["b", "c"]
    # Reduced fields are not applied twice, and a custom reducer's result survives.
    assert ran.read("b")["log"] == ["a"]
    assert ran.read("c")["log"] == ["a", "b"]
    assert ran.read("c")["facts"] == {"a": 1, "b": 1}


def test_replaying_the_first_node_runs_everything():
    assert _replay(_chain, "a")[0].names == ["a", "b", "c"]


def test_a_patch_reaches_the_node_and_the_nodes_after_it():
    ran, replayed = _replay(_chain, "b", patch={"set": {"q": "patched"}})
    assert ran.read("b")["q"] == ran.read("c")["q"] == "patched"
    assert replayed.state_patch == {"set": {"q": "patched"}}


def _uneven_join(ran: _Ran):
    """a -> b1 -> c1 -\\
       a -> b2 -------> join (waits for both) -> end"""
    g = StateGraph(_S)
    for name in ("a", "b1", "b2", "c1", "join", "end"):
        g.add_node(name, ran.node(name))
    g.add_edge(START, "a")
    g.add_edge("a", "b1")
    g.add_edge("a", "b2")
    g.add_edge("b1", "c1")
    g.add_edge(["c1", "b2"], "join")
    g.add_edge("join", "end")
    g.add_edge("end", END)
    return g.compile()


@pytest.mark.parametrize(
    "from_node, expected",
    [
        ("b1", ["b1", "b2", "c1", "end", "join"]),  # its sibling starts again too
        ("b2", ["b1", "b2", "c1", "end", "join"]),
        ("c1", ["c1", "end", "join"]),  # b2 is done: the join must not wait for it
        ("join", ["end", "join"]),
    ],
)
def test_a_join_fires_from_any_branch(from_node, expected):
    ran, _ = _replay(_uneven_join, from_node)
    assert ran.names == expected
    assert sorted(ran.read("join")["log"]) == ["a", "b1", "b2", "c1"]


def _map_reduce(ran: _Ran):
    g = StateGraph(_S)
    g.add_node("plan", ran.node("plan"))
    g.add_node("work", lambda s: ran.node("work")(s) and {"log": [s["item"]]})
    g.add_node("reduce", ran.node("reduce"))
    g.add_edge(START, "plan")
    g.add_conditional_edges("plan", lambda s: [Send("work", {"item": i}) for i in "xyz"], ["work"])
    g.add_edge("work", "reduce")
    g.add_edge("reduce", END)
    return g.compile()


def test_send_workers_each_get_their_own_item_back():
    ran, _ = _replay(_map_reduce, "work")
    assert ran.names == ["reduce", "work", "work", "work"]
    assert sorted(s["item"] for n, s in ran.seen if n == "work") == ["x", "y", "z"]
    assert sorted(ran.read("reduce")["log"]) == ["plan", "x", "y", "z"]
    assert "item" not in ran.read("reduce"), "a worker's payload is not graph state"


def _handoff(ran: _Ran):
    def supervisor(state):
        ran.node("supervisor")(state)
        done = "work" in state.get("log", [])
        return Command(goto="write" if done else "work", update={"log": ["supervisor"]})

    g = StateGraph(_S)
    g.add_node("supervisor", supervisor)
    g.add_node("work", ran.node("work"))
    g.add_node("write", ran.node("write"))
    g.add_edge(START, "supervisor")
    g.add_edge("work", "supervisor")
    g.add_edge("write", END)
    return g.compile()


def test_a_command_handoff_loop_continues():
    ran, _ = _replay(_handoff, "work")
    assert ran.names == ["supervisor", "work", "write"]


def _beside_a_subgraph(ran: _Ran):
    inner = StateGraph(_S)
    inner.add_node("ocr", ran.node("ocr"))
    inner.add_node("parse", lambda s: ran.node("parse")(s) and {"log": ["parse"]})
    inner.add_edge(START, "ocr")
    inner.add_edge("ocr", "parse")
    inner.add_edge("parse", END)


    g = StateGraph(_S)
    g.add_node("a", ran.node("a"))
    g.add_node("docs", inner.compile())
    g.add_node("b", ran.node("b"))
    g.add_node("join", ran.node("join"))
    g.add_edge(START, "a")
    g.add_edge("a", "docs")
    g.add_edge("a", "b")
    g.add_edge(["docs", "b"], "join")
    g.add_edge("join", END)
    return g.compile()


@pytest.mark.parametrize("from_node", ["b", "ocr", "parse"])
def test_a_subgraph_and_its_sibling_start_together(from_node):
    """A subgraph is rerun whole, whichever of its nodes was named."""
    ran, _ = _replay(_beside_a_subgraph, from_node)
    assert "a" not in ran.names
    assert {"ocr", "parse", "join"} <= set(ran.names)
    assert {"a", "b", "ocr", "parse"} <= set(ran.read("join")["log"])


def test_a_node_inside_a_subgraph_refuses_a_patch():
    with pytest.raises(ValueError, match="inside a subgraph"):
        _replay(_beside_a_subgraph, "parse", patch={"set": {"q": "y"}})


class _In(TypedDict):
    q: str


class _Private(TypedDict, total=False):
    secret: str


def _narrow_input(ran: _Ran):
    def make(state: _S) -> dict:
        return {**ran.node("make")(state), "secret": "s3"}

    def use(state: _Private) -> dict:
        return ran.node("use")(state)

    g = StateGraph(_S, input_schema=_In)
    g.add_node("make", make)
    g.add_node("use", use)
    g.add_node("last", ran.node("last"))
    g.add_edge(START, "make")
    g.add_edge("make", "use")
    g.add_edge("use", "last")
    g.add_edge("last", END)
    return g.compile()


def test_state_outside_the_input_schema_is_restored():
    ran, _ = _replay(_narrow_input, "use")
    assert ran.read("use") == {"secret": "s3"}
    assert ran.read("last") == {"q": "x", "log": ["make", "use"], "facts": {}}


def _conditional_entry(ran: _Ran):
    g = StateGraph(_S)
    for name in "abc":
        g.add_node(name, ran.node(name))
    g.add_conditional_edges(START, lambda s: "a", ["a", "c"])
    g.add_edge("a", "b")
    g.add_edge("b", END)
    g.add_edge("c", END)
    return g.compile()


def test_a_conditional_entry_is_not_asked_again():
    assert _replay(_conditional_entry, "b")[0].names == ["b"]
    assert _replay(_conditional_entry, "a")[0].names == ["a", "b"]


def test_the_callers_graph_is_left_alone():
    recorder = ArgusRecorder(semantic_judge=False)
    ran = _Ran()
    app = _uneven_join(ran)
    recorder.attach(app).invoke({"q": "x"})
    ReplayEngine().replay(recorder.run_ids[-1], "c1", app_factory=lambda: app)
    ran.seen.clear()
    app.invoke({"q": "x"})
    assert ran.names == ["a", "b1", "b2", "c1", "end", "join"]


def test_an_unknown_node_names_the_graphs_nodes():
    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(_chain(_Ran())).invoke({"q": "x"})
    with pytest.raises(ValueError, match="no node 'a'.*'join'"):
        g = StateGraph(_S)
        g.add_node("join", lambda s: {"q": "y"})
        g.add_edge(START, "join")
        ReplayEngine().replay(recorder.run_ids[-1], "a", app_factory=lambda: g)


def _loop_once(ran: _Ran):
    """plan -> a, b -> join -> check -> (plan, once) or end. ``b`` takes two steps."""
    g = StateGraph(_S)
    for name in ("plan", "a", "b", "b2", "join", "check", "end"):
        g.add_node(name, ran.node(name))
    g.add_edge(START, "plan")
    g.add_edge("plan", "a")
    g.add_edge("plan", "b")
    g.add_edge("b", "b2")
    g.add_edge(["a", "b2"], "join")
    g.add_edge("join", "check")
    g.add_conditional_edges(
        "check", lambda s: "plan" if s["log"].count("plan") < 2 else "end", ["plan", "end"]
    )
    g.add_edge("end", END)
    return g.compile()


_LOOP = ["a", "b", "b2", "check", "end", "join", "plan"]


@pytest.mark.parametrize(
    "from_node, expected",
    [
        ("check", sorted([*_LOOP, "check"])),
        # `a` is done on the first pass and is the fast branch on the second:
        # the join must wait for `b2` again, so it fires exactly twice.
        ("b2", sorted([*_LOOP, "b2", "check", "join"])),
        ("join", sorted([*_LOOP, "check", "join"])),
    ],
)
def test_a_join_fires_again_after_looping_back(from_node, expected):
    ran, _ = _replay(_loop_once, from_node)
    assert ran.names == expected
    for log in (s["log"] for n, s in ran.seen if n == "join"):
        assert log.count("a") == log.count("b2") == log.count("plan"), "fired before a branch"


def _join_with(second: str | None):
    """a -> b1 -> c1, a -> <second>, both into join, with a way back to a."""

    def build(ran: _Ran):
        g = StateGraph(_S)
        branches = ["c1", second] if second else ["c1"]
        for name in ("a", "b1", *branches, "join", "end"):
            g.add_node(name, ran.node(name))
        g.add_edge(START, "a")
        g.add_edge("a", "b1")
        g.add_edge("b1", "c1")
        if second:
            g.add_edge("a", second)
        g.add_edge(branches, "join")
        g.add_conditional_edges("join", lambda s: "end", ["a", "end"])
        g.add_edge("end", END)
        return g.compile()

    return build


@pytest.mark.parametrize("from_node", ["b1", "c1"])
@pytest.mark.parametrize("now", ["renamed", None])
def test_a_sibling_renamed_or_removed_in_the_fixed_app(from_node, now):
    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(_join_with("b2")(_Ran())).invoke({"q": "x"})
    ran = _Ran()
    new_id = ReplayEngine().replay(
        recorder.run_ids[-1], from_node, app_factory=lambda: _join_with(now)(ran)
    )
    assert load_run(new_id).overall_status == "clean"
    upstream = {"b1": ["b1", "c1"], "c1": ["c1"]}[from_node]
    assert ran.names == sorted([*upstream, "join", "end", *([now] if now else [])])


def test_a_node_inserted_before_the_replayed_one_is_not_started():
    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(_chain(_Ran())).invoke({"q": "x"})
    ran = _Ran()

    def fixed():
        g = StateGraph(_S)
        for name in ("a", "new", "b", "c"):
            g.add_node(name, ran.node(name))
        for edge in ((START, "a"), ("a", "new"), ("new", "b"), ("b", "c"), ("c", END)):
            g.add_edge(*edge)
        return g

    ReplayEngine().replay(recorder.run_ids[-1], "b", app_factory=fixed)
    assert ran.names == ["b", "c"]


def test_async_nodes_run():
    import asyncio

    def build(ran: _Ran):
        async def b(state):
            return ran.node("b")(state)

        g = StateGraph(_S)
        g.add_node("a", ran.node("a"))
        g.add_node("b", b)
        g.add_node("c", ran.node("c"))
        for edge in ((START, "a"), ("a", "b"), ("b", "c"), ("c", END)):
            g.add_edge(*edge)
        return g.compile()

    recorder = ArgusRecorder(semantic_judge=False)
    asyncio.run(recorder.attach(build(_Ran())).ainvoke({"q": "x"}))
    ran = _Ran()
    new_id = ReplayEngine().replay(recorder.run_ids[-1], "b", app_factory=lambda: build(ran))
    assert ran.names == ["b", "c"]
    assert load_run(new_id).overall_status == "clean"


def test_a_run_with_recorded_http_needs_a_flag():
    from argus.storage import _runs_path

    recorder = ArgusRecorder(semantic_judge=False)
    recorder.attach(_chain(_Ran())).invoke({"q": "x"})
    run_id = recorder.run_ids[-1]
    (_runs_path() / f"{run_id}.http.json").write_text("[{}]", encoding="utf-8")
    ran = _Ran()
    with pytest.raises(ValueError, match="--live-http"):
        ReplayEngine().replay(run_id, "b", app_factory=lambda: _chain(ran))
    assert ran.names == []
    ReplayEngine().replay(run_id, "b", app_factory=lambda: _chain(ran), live_http=True)
    assert ran.names == ["b", "c"]


def test_record_http_warns_when_set():
    import warnings

    from argus.models import ArgusConfig

    with pytest.warns(DeprecationWarning, match="record_http"):
        ArgusConfig(record_http=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ArgusConfig()
