"""A dict keyed by something other than a string is valid state, and grading must not
change whether the user's graph succeeds.

`{"pages": {1: "..."}}` used to raise `'int' object has no attribute 'lower'` inside the
rules; the recorder re-raised it, so a healthy graph failed as soon as ARGUS was attached.
Tuple / enum / bytes keys also broke saving the run (`json.dumps` refuses them).
"""

from __future__ import annotations

import enum
from typing import Any, TypedDict

import pytest

from argus.check import evaluate_run
from argus.recorder import ArgusRecorder
from argus.storage import load_run

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langchain_core.tools import tool  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402


class _Color(enum.Enum):
    RED = "red"


_KEYED = {
    "int": {1: "Revenue grew 12% this year.", 2: "Churn fell to 3%."},
    "none": {None: "no page"},
    "tuple": {(1, 2): "a span of pages"},
    "enum": {_Color.RED: "a colour"},
    "bytes": {b"raw": "bytes key"},
    "nested_in_list": {"rows": [{0: "first"}, {0: "second"}]},
}


class _S(TypedDict, total=False):
    pages: Any
    answer: str


def _run(read) -> Any:
    g = StateGraph(_S)
    g.add_node("read", read)
    g.add_node("answer", lambda s: {"answer": "Revenue grew 12% and churn fell to 3% this year."})
    g.add_edge(START, "read")
    g.add_edge("read", "answer")
    g.add_edge("answer", END)
    recorder = ArgusRecorder(semantic_judge=False)
    out = recorder.attach(g.compile()).invoke({})
    assert out["answer"].startswith("Revenue")
    return load_run(recorder.session.run_id)


@pytest.mark.integration
@pytest.mark.parametrize("keys", list(_KEYED), ids=list(_KEYED))
def test_a_node_returning_non_string_keys_grades_clean(keys):
    record = _run(lambda s: {"pages": _KEYED[keys]})
    assert record.overall_status == "clean"
    assert evaluate_run(record).passed is True
    # Saved and graded as text keys, so a reloaded run matches the live one.
    pages = record.steps[0].output_dict["pages"]
    assert all(isinstance(k, str) for k in pages)


@pytest.mark.integration
@pytest.mark.parametrize("keys", list(_KEYED), ids=list(_KEYED))
def test_a_tool_returning_non_string_keys_grades_clean(keys):
    @tool
    def load_pages(q: str) -> Any:
        """Load the report pages."""
        return _KEYED[keys]

    def read(state):
        load_pages.invoke({"q": "report"})
        return {"pages": "loaded"}

    record = _run(read)
    assert record.overall_status == "clean"
    assert evaluate_run(record).passed is True


@pytest.mark.integration
def test_a_failed_tool_with_non_string_keys_still_fails():
    """Reading keys as text must not hide a real failure beside them."""

    @tool
    def pay(ref: str) -> Any:
        """Take the payment."""
        return {1: "line item", "status": "declined"}

    def read(state):
        pay.invoke({"ref": "A1"})
        return {"pages": "paid"}

    record = _run(read)
    assert evaluate_run(record).passed is False
    assert "read" in evaluate_run(record).failing_nodes


class _Field(str, enum.Enum):
    ERROR = "error"


@pytest.mark.integration
def test_a_str_enum_key_keeps_its_value_and_is_still_graded():
    """A ``str`` enum key already is text: ``str()`` would rename ``error`` to ``_Field.ERROR``."""
    record = _run(lambda s: {"pages": {_Field.ERROR: "connection refused"}})
    assert list(record.steps[0].output_dict["pages"]) == ["error"]
    assert evaluate_run(record).passed is False
    assert "read" in evaluate_run(record).failing_nodes
