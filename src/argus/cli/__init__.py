from __future__ import annotations

from rich.console import Console  # shipped with the default argus-agents install
from rich.rule import Rule

_console = Console()


def print_footer() -> None:
    """Print the standard argus help footer after any command output."""
    _console.print(Rule(style="dim"))
    _console.print()
    _console.print(
        "  [dim]argus [bold]--help[/bold]  ·  full command reference & setup guide[/dim]"
    )
    _console.print()


def utc_time(stamp: str | None) -> str:
    """``2026-11-28  18:03 UTC`` from a stored ISO time. Run files store UTC (T13);
    without the label a run at 23:33 IST printed as 18:03 and read as local time."""
    return f"{stamp[:16].replace('T', '  ')} UTC" if stamp else ""
