"""T11 / T12: what a new dev needs is on the README's first screen, and the
checkpointer / interrupt / resume contract is documented."""

from __future__ import annotations

from pathlib import Path

import pytest

_README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
_FIRST_SCREEN = _README.split("## Bring Your Own Key")[0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "phrase",
    ["pytest --argus", "consumers=", "argus telemetry off", "ARGUS_TELEMETRY=0", "--app"],
)
def test_first_screen_has_the_onboarding_essentials(phrase):
    assert phrase in _FIRST_SCREEN


@pytest.mark.unit
@pytest.mark.parametrize(
    "phrase",
    [
        "### Checkpointers, interrupts and resume",
        "thread_id",
        "Command(resume=",
        "interrupted",
        "watcher.resume(",
        "config=",
    ],
)
def test_checkpointer_section(phrase):
    section = _README.split("### Checkpointers, interrupts and resume")[-1].split("\n## ")[0]
    assert phrase in ("### Checkpointers, interrupts and resume" + section)
