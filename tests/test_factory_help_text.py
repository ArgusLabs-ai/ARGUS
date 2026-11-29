"""T16: `argus ui --help` said the factory returns a StateGraph; replay docs said a
compiled graph. Both work; every `--app` now carries one shared sentence.

Read from the source, not rendered help: some typer versions drop `help=` inside
`Annotated`, so rendered output depends on the installed typer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from argus.cli.main import _FACTORY_HELP

_MAIN = Path(__file__).resolve().parents[1] / "src/argus/cli/main.py"


@pytest.mark.unit
def test_every_app_option_uses_the_shared_sentence():
    assert "returning your compiled graph" in _FACTORY_HELP
    source = _MAIN.read_text(encoding="utf-8")
    assert "returning a StateGraph" not in source
    assert source.count("_FACTORY_HELP") >= 4  # the constant + three --app options
