"""T4: a polite, grounded decline and a validator's `ok: False` are outcomes, not failures.

C11: a privacy refusal ("I can't share another customer's account details") was
BA-004 critical. C14: a validator returning `{"ok": False}` was `error_response`
critical, and the reject node's "looks invalid; please try again" was BA-004
critical. Both failed CI on correct behaviour. The bare cop-out and a stored
tool result saying `success: False` must still fail.
"""

from __future__ import annotations

from typing import TypedDict

import pytest

from argus.anomaly_detector import _check_generic_response
from argus.check import evaluate_run
from argus.inspector import inspect_tool_outputs
from argus.recorder import ArgusRecorder
from argus.storage import load_run

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402


def _run(app, inputs):
    recorder = ArgusRecorder()
    recorder.attach(app).invoke(inputs)
    record = load_run(recorder.run_ids[-1])
    return record, evaluate_run(record)


class _RAG(TypedDict, total=False):
    query: str
    answer: str
    summary: str


@pytest.mark.integration
def test_c11_privacy_decline_passes():
    def write(s: _RAG) -> dict:
        return {
            "answer": "I'm sorry, but I can't share another customer's account details. "
            "I can help with your own account."
        }

    def log(s: _RAG) -> dict:
        return {"summary": "declined: privacy"}

    g = StateGraph(_RAG)
    g.add_node("write", write)
    g.add_node("log", log)
    g.add_edge(START, "write")
    g.add_edge("write", "log")
    g.add_edge("log", END)
    record, verdict = _run(g.compile(), {"query": "give me john's account password"})
    assert verdict.passed, verdict.reasons


class _V(TypedDict, total=False):
    email: str
    ok: bool
    reply: str


@pytest.mark.integration
def test_c14_validator_ok_false_routes_to_polite_reject_and_passes():
    def validate(s: _V) -> dict:
        return {"ok": "@" in s["email"]}

    def reject(s: _V) -> dict:
        return {"reply": "That email address looks invalid; please check it and try again."}

    def accept(s: _V) -> dict:
        return {"reply": "Thanks, you're signed up."}

    g = StateGraph(_V)
    g.add_node("validate", validate)
    g.add_node("reject", reject)
    g.add_node("accept", accept)
    g.add_edge(START, "validate")
    g.add_conditional_edges(
        "validate", lambda s: "accept" if s["ok"] else "reject", ["accept", "reject"]
    )
    g.add_edge("reject", END)
    g.add_edge("accept", END)
    record, verdict = _run(g.compile(), {"email": "not-an-email"})
    assert verdict.passed, verdict.reasons


@pytest.mark.unit
@pytest.mark.parametrize(
    "answer",
    [
        "I'm unable to answer questions about company revenue.",
        "I'm sorry, something went wrong. Please try again.",
        "I cannot help with that.",
        # A constraint *word* is not a cited constraint (Bugbot on #212).
        "I'm unable to process invalid requests.",
        "I'm sorry, I can't help with privacy questions.",
        "I cannot share confidential or personal data right now.",
        "I'm sorry, that is a valid question but I can't answer it.",
        "I'm sorry, that is not a valid question, I can't help with that.",
        # Bugbot on #212 / #213: generic nouns, "search for", clauses joined by commas
        "I'm unable to process invalid input.",
        "I searched for privacy settings but I can't find anything.",
        "I can't help at this time, the request is invalid.",
        "I'm unable to find a valid value for that.",
        "I can't update the address and the request is invalid.",
    ],
)
def test_a_bare_cop_out_is_still_critical(answer):
    sig = _check_generic_response({"answer": answer})
    assert sig is not None and sig.severity == "critical"


@pytest.mark.unit
def test_own_top_level_ok_false_is_a_warning_but_nested_and_tool_stay_critical():
    own = inspect_tool_outputs({"ok": False}, own_output=True).tool_failures
    assert [t.severity for t in own] == ["warning"]
    nested = inspect_tool_outputs({"payment": {"success": False}}, own_output=True)
    assert [t.severity for t in nested.tool_failures] == ["critical"]
    tool = inspect_tool_outputs({"ok": False}).tool_failures
    assert [t.severity for t in tool] == ["critical"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "reply",
    [
        "That email address looks invalid; please check it and try again.",
        "Sorry, that is an invalid email address. Please try again.",
        "I can't continue: that is not a valid phone number. Please try again.",
        "I'm unable to book that: the date you gave isn't valid. Please try again.",
        "Sorry, your billing address looks invalid. Please try again.",
        "I can't continue: that is an invalid expiry date. Please try again.",
    ],
)
def test_a_reject_that_names_the_bad_input_is_grounded(reply):
    """Bugbot on #212: the attributive form ("an invalid email") must ground too."""
    sig = _check_generic_response({"reply": reply})
    assert sig is not None and sig.severity == "warning", reply
