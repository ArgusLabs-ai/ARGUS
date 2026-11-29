"""T6: a chat-model reply with no usage and no finish_reason is still a model call.

`call_from_llm_outputs` returned None for it, so the step had no `llm_usage` and
every model-output rule (D12 ungrounded number, truncation, …) silently skipped
the node. GenericFakeChatModel, and some custom wrappers, send exactly that.
"""

from __future__ import annotations

from typing import TypedDict

import pytest

from argus.check import evaluate_run
from argus.llm_tracker import call_from_llm_outputs
from argus.recorder import ArgusRecorder
from argus.storage import load_run

pytest.importorskip("langgraph")

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402


class _S(TypedDict, total=False):
    query: str
    docs: list
    answer: str


def _graph(reply: str):
    model = GenericFakeChatModel(messages=iter([AIMessage(content=reply)]))

    def search(s: _S) -> dict:
        return {"docs": ["Acme's 2025 revenue was $12M."]}

    def write(s: _S) -> dict:
        return {"answer": model.invoke(s["query"]).content}

    g = StateGraph(_S)
    g.add_node("search", search)
    g.add_node("write", write)
    g.add_edge(START, "search")
    g.add_edge("search", "write")
    g.add_edge("write", END)
    return g.compile()


def _grade(reply: str):
    recorder = ArgusRecorder()
    recorder.attach(_graph(reply)).invoke({"query": "What was Acme's 2025 revenue?"})
    record = load_run(recorder.run_ids[-1])
    return record, evaluate_run(record)


@pytest.mark.integration
def test_an_ungrounded_number_from_a_model_with_no_usage_fails():
    record, verdict = _grade("Acme's 2025 revenue was $45M")
    write = next(s for s in record.steps if s.node_name == "write")
    assert write.llm_usage is not None and write.llm_usage.calls
    assert not verdict.passed
    assert any(f.type == "ungrounded_number" and f.node == "write" for f in record.findings)


@pytest.mark.integration
def test_a_grounded_number_from_a_model_with_no_usage_passes():
    _record, verdict = _grade("Acme's 2025 revenue was $12M")
    assert verdict.passed, verdict.reasons


@pytest.mark.unit
def test_an_empty_generation_is_still_not_a_call():
    assert call_from_llm_outputs({"generations": [[]]}) is None
    assert call_from_llm_outputs({}) is None
