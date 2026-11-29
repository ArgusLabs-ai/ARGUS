"""T14: `$ARGUS_DIR` is the project root (the folder that holds `.argus/`), not the
`.argus` folder. `ARGUS_DIR=/p/.argus` writes `/p/.argus/.argus/runs`."""

from __future__ import annotations

from pathlib import Path

import pytest

from argus.storage import resolve_project_root

_ROOT = Path(__file__).resolve().parents[1]
_PHRASE = "the folder that contains .argus/"


@pytest.mark.unit
def test_argus_dir_is_the_project_root(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_DIR", str(tmp_path))
    assert resolve_project_root() == tmp_path


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "src/argus/cli/cmd_doctor.py",
        "src/argus/cli/ui_serving.py",
        "src/argus/data/skills/argus-debug/SKILL.md",
        "README.md",
    ],
)
def test_every_mention_says_what_argus_dir_points_at(path):
    assert _PHRASE in (_ROOT / path).read_text(encoding="utf-8")
