from __future__ import annotations

import asyncio
import copy
import importlib
import importlib.util
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from argus.ledger import LedgerRow, build_ledger
from argus.models import RunRecord
from argus.storage import load_run
from argus.utils.serializer import safe_deserialize


def _rows(record: RunRecord) -> list[LedgerRow]:
    """The run's notebook. Every replay path re-feeds a row from here.

    Not ``record.steps`` directly: the ledger is the graded view of the run, so
    it already drops the branch that never ran and folds reduced fields the way
    the graph really merged them. Replaying off the raw steps meant replay and
    `argus check` could disagree about what a node was handed.
    """
    return build_ledger(
        record.steps, record.initial_state, record.reducer_kinds, record.state_keys
    )


def _row(record: RunRecord, node_name: str) -> LedgerRow:
    rows = _rows(record)
    row = next((r for r in rows if r.node == node_name), None)
    if row is None:
        raise ValueError(
            f"Node '{node_name}' not found in run '{record.run_id}'. "
            f"Available nodes: {[r.node for r in rows]}"
        )
    return row


def _node_from_app(app: Any, node_name: str) -> Callable[[Any], Any]:
    """The user's real node function, taken off their compiled graph.

    Read, not wrapped: `attach`/`compile` are left alone and nothing is patched.
    ponytail: `.bound` is LangGraph's own runnable for the node — swap this for
    a public accessor if one ever lands.
    """
    if not hasattr(app, "invoke") and hasattr(app, "compile"):
        # A factory that returns the builder, as the --app docs once said to.
        app = app.compile()
    node = (getattr(app, "nodes", None) or {}).get(node_name)
    bound = getattr(node, "bound", None)
    if bound is None or not hasattr(bound, "invoke"):
        available = [n for n in (getattr(app, "nodes", None) or {}) if not n.startswith("__")]
        raise ValueError(
            f"The app given has no runnable node '{node_name}'. Its nodes are: {available}"
        )
    # The row is a dict; a dataclass / pydantic state node expects its schema
    # object. LangGraph coerces with the node's own mapper (None for TypedDict).
    mapper = getattr(node, "mapper", None)
    if mapper is None:
        return bound.invoke
    return lambda state: bound.invoke(mapper(state))


def _crashed(session: Any) -> bool:
    """A node raised and the session recorded it: that crashed run is the rerun's
    answer, as in ``_replay_direct``. A failure before any node ran (the input
    state did not validate) recorded nothing, and is still an error."""
    return any(e.status == "crashed" for e in (getattr(session, "_events", None) or []))


def _smart_merge(state: dict, partial: dict) -> dict:
    """Merge partial output into state, respecting list-append semantics.

    LangGraph reducers (e.g. ``Annotated[list, operator.add]``) append list
    outputs instead of overwriting.  The naive ``{**state, **partial}`` merge
    destroys this: a node returning ``{"messages": [new_msg]}`` replaces
    the entire messages list instead of appending.

    Heuristic: if a key exists in both *state* and *partial* and both
    values are lists, we concatenate them (matching ``operator.add``).
    For all other types we overwrite (matching ``operator.setitem``).
    """
    merged = dict(state)
    for key, value in partial.items():
        if key in merged and isinstance(merged[key], list) and isinstance(value, list):
            merged[key] = merged[key] + value
        else:
            merged[key] = value
    return merged


def _make_llm_inv_config():
    """Return LLMInvestigationConfig if LLM calls are available, else None."""
    from argus.llm_proxy import is_available

    if not is_available():
        return None
    try:
        from argus.models import LLMInvestigationConfig

        return LLMInvestigationConfig(enabled=True, always_investigate=False)
    except Exception:
        return None


class ReplayEngine:
    """Loads a saved run's state at a specific node and re-runs the pipeline from there.

    **Where the code comes from is decided, not guessed (#79).** A rerun needs
    two halves: the state, which the run file always has, and the functions,
    which it may not. The state half is the ledger row in every mode. For the
    code half there are exactly two sources:

      1. **The caller's graph** — ``replay_live(..., app=...)`` reads the node
         off a compiled graph the caller passes, and ``app_factory`` rebuilds
         one. This is the path for every run :class:`argus.recorder.ArgusRecorder`
         records: a fix in the user's code is what gets exercised, and nothing
         is imported behind their back.
      2. **References in the run file** — ``node_fn_refs``. Nothing records them
         any more; run files saved before the wrap path was removed (#83), and
         those ``argus locate`` filled in, keep working from them.

    What is deliberately gone is a third: replay used to *manufacture* the
    references it lacked, scanning the project (with an LLM) to guess where each
    node's function lived, then importing it. That is "re-import live functions
    as the default", which the pivot brief §5 rules out — and it failed opaquely,
    since a wrong guess re-runs the wrong function and reports it as your node.
    A trace with no ``--app`` is now an error pointing at ``argus check``.
    """

    def __init__(self, max_field_size: int = 50_000) -> None:
        self._max_field_size = max_field_size

    @staticmethod
    def _patch_input(
        input_state: dict[str, Any],
        patch: dict[str, Any] | None,
        create_missing: bool,
        node_name: str,
    ) -> dict[str, Any]:
        """Apply an optional state patch to a recorded input state.

        Patching happens on the raw recorded dict *before* deserialization, so
        typed states (pydantic / dataclass / TypedDict) are validated by the
        deserializer against the patched values rather than bypassed.
        """
        if not patch:
            return input_state
        from argus.state_patch import PatchError, apply_patch

        try:
            return apply_patch(input_state, patch, create_missing=create_missing)
        except PatchError as exc:
            raise PatchError(f"cannot patch input state for node '{node_name}': {exc}") from exc

    def replay_node(
        self,
        run_id: str,
        node_name: str,
        state_type: type | None = None,
        patch: dict[str, Any] | None = None,
        create_missing: bool = False,
    ) -> str:
        """Re-execute a single node in isolation using its original input state.

        Imports the node function via stored node_fn_refs, runs it with the
        original input_state, and records a single-step RunRecord.

        Args:
            run_id: the run-id (or prefix) to replay from
            node_name: the node to re-run
            state_type: optional state type class for deserialization
            patch: optional state patch applied to the node's recorded input
                before replaying (see :mod:`argus.state_patch`)
            create_missing: allow the patch to create keys that do not exist

        Returns:
            new run-id of the single-node replay run
        """
        from argus.session import ArgusSession

        record = load_run(run_id)
        row = _row(record, node_name)

        if not record.node_fn_refs or node_name not in record.node_fn_refs:
            raise ValueError(
                f"No stored function reference for node '{node_name}'. This run was "
                f"recorded as a trace, which holds state and not code — pass the graph "
                f"it came from (`--app module:factory`) to re-run the node, or grade "
                f"the saved run with: argus check {run_id}"
            )

        raw_state = self._patch_input(row.input_state, patch, create_missing, node_name)
        state = safe_deserialize(raw_state, state_type)
        fp = (record.node_fn_paths or {}).get(node_name)
        fn = _import_fn(record.node_fn_refs[node_name], file_path=fp)

        session = ArgusSession(
            max_field_size=self._max_field_size,
            llm_investigation=_make_llm_inv_config(),
        )
        session.set_node_names([node_name])
        session.set_edges({})
        session.parent_run_id = record.run_id
        session.replay_from_step = node_name
        session.state_patch = patch or None
        session.node_fn_refs = {node_name: record.node_fn_refs[node_name]}

        wrapped = session.wrap(node_name, fn)
        wrapped(state)

        session.finalize()
        return session.run_id

    def replay_live(
        self,
        run_id: str,
        node_name: str,
        app: Any = None,
        state_type: type | None = None,
        patch: dict[str, Any] | None = None,
        create_missing: bool = False,
    ) -> str:
        """Re-run one node: its input from the notebook, its code from the user's app.

        The two halves of a rerun come from different places on purpose. The
        input is the ledger row — the state that node really saw, rebuilt from
        the steps that passed, which are never re-executed. The function is
        whatever the caller's live graph holds now, so a fix to the node is what
        gets exercised. The row's old update stays in the old run as the
        baseline: "last time this returned ``{}``".

        A trace has no functions in it. Without an app there is nothing to run,
        so this refuses rather than re-running a placeholder — grading a saved
        run without a graph is ``argus check``.

        Returns the new run-id. The replayed run is untouched.
        """
        from argus.session import ArgusSession

        if app is None:
            raise ValueError(
                f"Replaying '{node_name}' needs the app it came from — a trace holds "
                f"state, not code. Pass the compiled graph, or grade the saved run "
                f"with: argus check {run_id}"
            )

        record = load_run(run_id)
        row = _row(record, node_name)
        fn = _node_from_app(app, node_name)

        raw_state = self._patch_input(row.input_state, patch, create_missing, node_name)
        state = safe_deserialize(raw_state, state_type)

        session = ArgusSession(
            max_field_size=self._max_field_size,
            llm_investigation=_make_llm_inv_config(),
        )
        session.set_node_names([node_name])
        session.set_edges({})
        session.parent_run_id = record.run_id
        session.replay_from_step = node_name
        session.state_patch = patch or None

        try:
            session.wrap(node_name, fn)(state)
        except Exception:
            if not _crashed(session):
                raise
        session.finalize()
        return session.run_id

    def replay(
        self,
        run_id: str,
        from_node: str,
        app_factory: Callable[[], Any] | None = None,
        state_type: type | None = None,
        patch: dict[str, Any] | None = None,
        create_missing: bool = False,
        live_http: bool = False,
    ) -> str:
        """Replay a run starting from from_node.

        Args:
            run_id: the run-id (or prefix) to replay from
            from_node: the node name to start replay from
            app_factory: optional — only needed if the run has no stored node_fn_refs
            state_type: optional state type class for deserialization
            patch: optional state patch applied to from_node's recorded input
                before replaying (see :mod:`argus.state_patch`).  Upstream
                nodes stay frozen, so only the resumed trajectory changes.
            create_missing: allow the patch to create keys that do not exist
            live_http: required for a run saved with recorded HTTP responses.
                Those used to answer its calls; now the calls are really made.

        Returns:
            new run-id of the replay run
        """
        record = load_run(run_id)
        row = _row(record, from_node)
        if not live_http and _has_recorded_http(record.run_id):
            raise ValueError(
                f"Run '{record.run_id}' was saved with recorded HTTP responses, which ARGUS no "
                f"longer plays back. Replaying it makes the calls for real, so an email is sent "
                "or a card charged again. If that is fine, run `argus replay` with --live-http."
            )

        # A run file that names its own functions (saved before the wrap path
        # was removed, or filled in by `argus locate`) replays from them. A trace
        # does not, and replay does not go looking: the code has to come from
        # the caller (#79).
        if record.node_fn_refs:
            raw_state = self._patch_input(row.input_state, patch, create_missing, from_node)
            return self._replay_direct(
                record, from_node, safe_deserialize(raw_state, state_type), patch
            )

        if app_factory is not None:
            return self._replay_with_factory(
                record, from_node, app_factory, state_type, patch, create_missing
            )

        raise ValueError(
            f"Cannot replay '{from_node}': this run was recorded as a trace, which "
            f"holds state and not code. Pass the graph it came from "
            f"(`--app module:factory`), or grade the saved run with: argus check {run_id}"
        )

    def _replay_direct(
        self,
        record: RunRecord,
        from_node: str,
        state: Any,
        patch: dict[str, Any] | None = None,
    ) -> str:
        """Replay by importing node functions directly — no factory needed."""
        from argus.session import ArgusSession

        # Import each node function from the stored refs
        node_fns: dict[str, Callable] = {}
        fn_paths = record.node_fn_paths or {}
        for name, ref in record.node_fn_refs.items():
            node_fns[name] = _import_fn(ref, file_path=fn_paths.get(name))

        # Build execution order from the original run's steps (deduplicated, preserves order)
        seen: set[str] = set()
        execution_order: list[str] = []
        reached_from = False
        for s in record.steps:
            if s.node_name == from_node:
                reached_from = True
            if reached_from and s.node_name not in seen:
                seen.add(s.node_name)
                execution_order.append(s.node_name)

        session = ArgusSession(
            max_field_size=self._max_field_size,
            llm_investigation=_make_llm_inv_config(),
        )
        session.set_node_names(record.graph_node_names)
        session.set_edges(record.graph_edge_map)
        session.parent_run_id = record.run_id
        session.replay_from_step = from_node
        session.state_patch = patch or None
        session.node_fn_refs = record.node_fn_refs

        # Store original function refs for inspector type-hint analysis
        session.node_fn_registry = node_fns

        # Wrap and run each node in the recorded execution order.
        # LangGraph nodes return partial state updates (only changed keys),
        # so we merge each output into the running state before passing to
        # the next node — mimicking what LangGraph's reducer does.
        wrapped = {name: session.wrap(name, fn) for name, fn in node_fns.items()}

        for node_name in execution_order:
            fn = wrapped.get(node_name)
            if fn is None:
                raise ValueError(
                    f"Node '{node_name}' has no stored function reference. "
                    f"Available: {list(record.node_fn_refs.keys())}"
                )
            try:
                partial = fn(state)
            except Exception:
                # The pipeline itself raised. The session has recorded the
                # crash as this replay's run, which is the answer the
                # rerun was asked for, so return it rather than failing
                # the job with a bare exception message ("'amount_usd'").
                break
            if isinstance(partial, dict) and isinstance(state, dict):
                state = _smart_merge(state, partial)
            else:
                state = partial

        session.finalize()
        return session.run_id

    def _replay_with_factory(
        self,
        record: RunRecord,
        from_node: str,
        app_factory: Callable[[], Any],
        state_type: type | None = None,
        patch: dict[str, Any] | None = None,
        create_missing: bool = False,
    ) -> str:
        """Rerun the tail on the caller's graph, recorded like any other run.

        Nothing is wrapped: a copy of the builder starts at ``from_node``
        instead of START, and ``ArgusRecorder`` records it. What ran earlier is
        not executed again; its writes are already in the state it starts with.
        """
        from argus.recorder import ArgusRecorder

        try:
            graph = app_factory()
        except Exception as exc:
            raise ValueError(
                f"app_factory raised an error: {exc}. "
                "The factory should be a zero-arg function that returns a "
                "StateGraph or CompiledGraph."
            ) from exc

        if graph is None:
            raise ValueError(
                "app_factory returned None. It should return a LangGraph "
                "StateGraph or CompiledGraph."
            )

        if isinstance(graph, dict):
            raise ValueError(
                "app_factory returned a dict instead of a StateGraph. "
                "This usually means the factory runs the graph and returns "
                "its result. The factory should return the graph itself.\n\n"
                "  def build_graph():\n"
                "      graph = StateGraph(MyState)\n"
                "      graph.add_node(...)\n"
                "      return graph  # or graph.compile(), not .invoke()\n\n"
                "Set the correct factory via argus ui --app module:fn or in "
                "the dashboard settings."
            )

        # A compiled graph (or an attached recorder's binding) keeps it on `.builder`.
        builder = getattr(graph, "builder", graph)
        if not hasattr(builder, "waiting_edges") or not hasattr(builder, "compile"):
            raise ValueError(
                "app_factory must return a LangGraph StateGraph or CompiledGraph. "
                "Got: " + type(graph).__name__
            )

        raw_input = _row(record, from_node).input_state
        patched = self._patch_input(raw_input, patch, create_missing, from_node)
        start = _tail_start(record, from_node, builder)
        if patch:
            if from_node not in builder.nodes:
                raise ValueError(
                    f"'{from_node}' runs inside a subgraph, which is rerun as a whole, so "
                    f"its input cannot be patched. Replay without the patch."
                )
            # The patched node reads its own input; later nodes read the state.
            start.entries[0] = (from_node, patched)
            for key in raw_input.keys() - patched.keys():
                start.state.pop(key, None)
            for key, value in patched.items():
                if key not in raw_input or raw_input[key] != value:
                    start.state[key] = value

        sends: list[Any] = []
        tail = _tail_builder(builder, start, sends).compile(store=getattr(graph, "store", None))
        _seed_joins(tail, start.joins)
        from langgraph.types import Send

        for name, raw in start.entries:
            # `Send` skips the node's input mapper (None for a TypedDict state).
            mapper = getattr(tail.nodes[name], "mapper", None)
            value = safe_deserialize(raw, state_type)
            if mapper is not None and isinstance(value, dict):
                value = mapper(value)
            sends.append(Send(name, value))

        class _ReplayRecorder(ArgusRecorder):
            def _new_session(self) -> Any:
                session = super()._new_session()
                session.parent_run_id = record.run_id
                session.replay_from_step = from_node
                session.state_patch = patch or None
                return session

        # No baseline: it describes whole runs, and this is the end of one.
        recorder = _ReplayRecorder(
            max_field_size=self._max_field_size,
            semantic_judge=False,
            baseline={},
            agent=record.agent,
        )
        app = recorder.attach(tail)
        # The conditional entry is ours, not a step of the user's graph.
        recorder._subgraphs.add("__start__")
        try:
            state = safe_deserialize(start.state, None)
            if _has_async_nodes(tail):  # `invoke` cannot run an `async def` node
                asyncio.run(app.ainvoke(state))
            else:
                app.invoke(state)
        except Exception:
            if not _crashed(recorder.session):
                raise
        if not recorder.run_ids:
            raise RuntimeError(f"The replay from '{from_node}' ran but its run was not saved.")
        return recorder.run_ids[-1]


def _has_recorded_http(run_id: str) -> bool:
    """Whether an old version saved HTTP responses beside this run."""
    from argus.storage import _candidate_runs_dirs

    return any((d / f"{run_id}.http.json").exists() for d in _candidate_runs_dirs())


def _has_async_nodes(app: Any) -> bool:
    from argus.recorder import _async_node_names

    graphs = [app, *(sub for _, sub in app.get_subgraphs(recurse=True))]
    return any(_async_node_names(g) for g in graphs)


@dataclass
class _TailStart:
    """Where a rerun of the end of a graph begins."""

    state: dict[str, Any]  # what the steps that are not rerun left behind
    entries: list[tuple[str, dict[str, Any]]]  # (node, its input); from_node first
    # (sources, target) of a join -> the sources it had already heard from
    joins: dict[tuple[tuple[str, ...], str], set[str]]


def _tail_start(record: RunRecord, from_node: str, builder: Any) -> _TailStart:
    """Read off the run what to start with, and beside what, at ``from_node``.

    Steps that ran in parallel with ``from_node`` start again with it: the node
    that joins them waits for all of them.
    """
    nodes = set(builder.nodes)
    # A graph with a conditional entry records `__start__` as a step.
    rows = [r for r in _rows(record) if r.node != "__start__"]
    steps = {e.step_index: e.superstep or "" for e in record.steps if e.status != "skipped"}

    def outer(row: LedgerRow) -> str:
        """The top-level node a row belongs to: itself, or the subgraph it ran in.
        Not in ``nodes`` when the app given no longer has it."""
        if row.node in nodes:
            return row.node
        return steps.get(row.step_index, "").split(":", 1)[0]

    def group(row: LedgerRow) -> str:
        """Equal for rows of one superstep, and for all rows of one subgraph call."""
        step = steps.get(row.step_index, "")
        return step.split("|")[0].split("#")[0] if row.node not in nodes else step

    # The recorded map misses edges LangGraph cannot draw (behind an unannotated
    # `Command`), so the builder's own edges and the routes taken are added.
    links: dict[str, set[str]] = defaultdict(set)
    for source, targets in record.graph_edge_map.items():
        links[source].update(targets)
    for source, target in builder.edges:
        links[source].add(target)
    for sources, target in builder.waiting_edges:
        for source in sources:
            links[source].add(target)
    for row in rows:
        links[row.node].update(row.goto)
        if row.node not in nodes:
            links[outer(row)].add(row.node)
            links[row.node].add(outer(row))

    def reaches(source: str, stop: set[str] | frozenset[str] = frozenset()) -> set[str]:
        """Nodes that can run after ``source``; paths end at a node in ``stop``."""
        seen: set[str] = set()
        todo = [source]
        while todo:
            for nxt in links.get(todo.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    if nxt not in stop:
                        todo.append(nxt)
        return seen

    at = next((i for i, r in enumerate(rows) if r.node == from_node), None)
    if at is None or outer(rows[at]) not in nodes:
        raise ValueError(
            f"The app given has no node '{from_node}'. Its nodes are: {sorted(nodes)}"
        )
    where = group(rows[at])
    together = [i for i, r in enumerate(rows) if i == at or (where and group(r) == where)]
    cut = min(together)
    # A subgraph's rows do not say which superstep it ran in. One that ended just
    # before this one, and does not lead to it, ran beside it.
    while (
        cut
        and rows[cut - 1].node not in nodes
        and outer(rows[cut - 1]) in nodes
        and from_node not in reaches(rows[cut - 1].node)
    ):
        cut -= 1
        together.append(cut)

    state = dict(rows[cut - 1].state_after if cut else record.initial_state)
    names = [rows[i].node for i in together]
    own_input = rows[at].input_state
    plain = from_node in nodes and names.count(from_node) == 1
    if plain and own_input.keys() <= set(builder.channels):
        # What the node really read beats the notebook's fold, which cannot run
        # a custom reducer. Not for a `Send` worker: its input is not the state.
        # ponytail: a lone worker whose payload keys are all state keys still
        # passes for a plain node; record the dispatch if that ever matters.
        state.update(own_input)

    entries: list[tuple[str, dict[str, Any]]] = []
    covered: set[str] = set()

    def enter(row: LedgerRow) -> None:
        name = outer(row)
        if name not in nodes:
            return  # renamed or removed since the run
        covered.update({row.node, name}, reaches(row.node))
        if row.node in nodes:
            entries.append((name, row.input_state))
        elif all(name != n for n, _ in entries):
            entries.append((name, state))  # a subgraph starts over, from the state

    for i in [at, *(i for i in together if i != at)]:
        enter(rows[i])
    # Anything that ran later and cannot be reached from here was on a parallel
    # branch: start it too, or whatever joins the branches never runs.
    for row in rows[cut:]:
        if row.node not in covered and outer(row) not in covered:
            enter(row)

    # A node that follows a finished one and has no row is new in this app (a
    # renamed sibling), or the run stopped before it. Unless it leads into, or
    # follows, a node that starts anyway, it starts too.
    # ponytail: plain edges only; a new node behind a router is not started,
    # since nothing recorded says whether the router would have picked it.
    done = {outer(r) for r in rows[:cut]} - {n for n, _ in entries}
    ran = {outer(r) for r in rows}
    for source, target in sorted(builder.edges):
        if source not in done | {"__start__"} or target in ran or target not in nodes:
            continue
        started = {n for n, _ in entries}
        ahead = reaches(target, done) | {target}
        if not started & ahead and all(target not in reaches(n, done) for n in started):
            entries.append((target, state))

    # What each join had heard when the rerun starts. Firing empties it, so in a
    # loop only the current pass counts. A subgraph reports once, at its last row.
    joins: dict[tuple[tuple[str, ...], str], set[str]] = {}
    last = {group(r) or str(i): i for i, r in enumerate(rows[:cut]) if r.node not in nodes}
    for sources, target in builder.waiting_edges:
        heard: set[str] = set()
        for i, row in enumerate(rows[:cut]):
            if row.node not in nodes and last[group(row) or str(i)] != i:
                continue
            if outer(row) in sources:
                heard.add(outer(row))
            if heard == set(sources):
                heard = set()
        joins[sources, target] = heard - {n for n, _ in entries}
    return _TailStart(state, entries, joins)


def _tail_builder(builder: Any, start: _TailStart, sends: list[Any]) -> Any:
    """A copy of ``builder`` whose START goes to ``sends``. The original, and
    every node in it, is left as it was."""
    from langgraph.graph import START

    class _AnyKey(dict):  # type: ignore[type-arg]
        """Input schema: every key the graph has, private ones included."""

    tail = copy.copy(builder)
    tail.compiled = False
    tail.nodes = dict(builder.nodes)
    tail.channels = dict(builder.channels)
    tail.edges = {e for e in builder.edges if e[0] != START}
    tail.branches = defaultdict(dict)
    tail.branches.update({k: dict(v) for k, v in builder.branches.items() if k != START})
    tail.schemas = {**builder.schemas, _AnyKey: dict(builder.channels)}
    tail.input_schema = _AnyKey
    tail.add_conditional_edges(START, lambda _state: sends, sorted({n for n, _ in start.entries}))
    return tail


def _seed_joins(tail: Any, joins: dict[tuple[tuple[str, ...], str], set[str]]) -> None:
    """Tell each join about the branches that finished before the rerun starts.

    They will not report again on this pass. The join itself is left whole: in a
    loop it has to wait for every branch the next time round.
    """
    from langgraph.graph import START
    from langgraph.pregel._write import ChannelWrite, ChannelWriteEntry

    for (sources, target), heard in joins.items():
        # The channel name is LangGraph's own (`CompiledStateGraph.attach_edge`).
        channel = f"join:{'+'.join(sources)}:{target}"
        if channel not in tail.channels:
            raise RuntimeError(f"Cannot replay: this LangGraph has no channel '{channel}'.")
        if heard:
            tail.nodes[START].writers.append(
                ChannelWrite([ChannelWriteEntry(channel, s) for s in sorted(heard)])
            )


def _strip_line_number(path: str) -> str:
    """Remove trailing ``:line_number`` from a ``file:line`` path.

    Handles both old format (``src/foo.py``) and new format
    (``src/foo.py:42``).
    """
    if ":" in path and path.rsplit(":", 1)[1].isdigit():
        return path.rsplit(":", 1)[0]
    return path


def _import_fn(ref: str, file_path: str | None = None) -> Callable:
    """Import a function from a 'module:qualname' reference.

    Handles both simple names (module:func) and nested qualnames
    (module:Class.method).  When *file_path* is provided, it is used as a
    last-resort fallback via ``spec_from_file_location`` — no ``__init__.py``
    required in parent directories.
    """
    # Strip line number suffix from file_path (e.g. "src/foo.py:42" → "src/foo.py")
    if file_path:
        file_path = _strip_line_number(file_path)

    if ":" not in ref:
        raise ValueError(f"Invalid function ref '{ref}' — expected 'module:qualname'")

    module_path, qualname = ref.rsplit(":", 1)

    # Ensure cwd is importable
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    try:
        # Force-reload so replay always picks up the user's latest code fixes.
        # Without this, Python's module cache (sys.modules) would serve the
        # stale version from when argus ui first imported the module.
        if module_path in sys.modules:
            module = importlib.reload(sys.modules[module_path])
        else:
            module = importlib.import_module(module_path)
    except ImportError:
        # Module not on sys.path — search for the .py file or package under CWD
        # (handles pipelines run from subdirectories)
        top_level = module_path.split(".")[0]
        found = list(Path.cwd().rglob(f"{top_level}.py"))
        # Also search for packages (directories with __init__.py)
        if not found:
            found = [p.parent for p in Path.cwd().rglob(f"{top_level}/__init__.py")]
        if found:
            parent = str(found[0].parent)
            if parent not in sys.path:
                sys.path.insert(0, parent)
            try:
                module = importlib.import_module(module_path)
            except ImportError as e2:
                # Fall through to file-path fallback below
                if not file_path:
                    raise ImportError(f"Cannot import module '{module_path}': {e2}") from e2
                module = _load_module_from_file(module_path, file_path)
        else:
            if file_path:
                module = _load_module_from_file(module_path, file_path)
            else:
                raise ImportError(
                    f"Cannot import module '{module_path}': not found on sys.path "
                    f"or under {Path.cwd()}"
                )

    # Walk the qualname (handles Class.method, nested classes, etc.)
    obj: Any = module
    for attr in qualname.split("."):
        obj = getattr(obj, attr, None)
        if obj is None:
            raise AttributeError(
                f"'{attr}' not found in '{module_path}' while resolving '{qualname}'"
            )

    if not callable(obj):
        raise TypeError(f"'{ref}' resolved to {type(obj).__name__}, not a callable")

    return obj


def _load_module_from_file(module_path: str, file_path: str) -> Any:
    """Load a module directly from a .py file — no __init__.py required."""
    abs_path = Path.cwd() / file_path
    if not abs_path.exists():
        # The path is stored relative to where the pipeline ran, so this is
        # almost always `argus ui` serving the run from a different folder.
        raise ImportError(
            f"Can't find the code for this run. It was recorded as '{file_path}', "
            f"relative to the folder the pipeline ran in, but `argus ui` is running "
            f"in {Path.cwd()} and there is no such file there. Start `argus ui` "
            f"from the project folder that produced this run, then rerun."
        )
    spec = importlib.util.spec_from_file_location(module_path, str(abs_path))
    if spec is None or spec.loader is None:
        raise ImportError(
            f"Cannot import module '{module_path}': "
            f"spec_from_file_location failed for '{abs_path}'"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_path] = module
    spec.loader.exec_module(module)
    return module
