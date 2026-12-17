"""Drive the real ocsm CLI in-process, with every ocsm console captured.

``typer.testing.CliRunner`` swaps ``sys.stdout``, but the ocsm consoles wrap
the *original* stdout buffer at import time and live as separate names in each
``cmd_*`` module. :func:`captured_console` therefore rebinds all of them (and
keeps the originals referenced, so their wrappers are not collected while a
test runs); :func:`invoke` runs a command line through ``ocsm.cli.app``.
"""

from __future__ import annotations

import builtins
import io
import sys
from contextlib import contextmanager
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
if str(_TESTS.parent / "src") not in sys.path:
    sys.path.insert(0, str(_TESTS.parent / "src"))


def modules() -> tuple:
    """The CLI assembly plus every module that bound its own ``console`` name."""
    import ocsm.cli as cli
    import ocsm.cmd_etd as cmd_etd
    import ocsm.cmd_export as cmd_export
    import ocsm.cmd_import as cmd_import
    import ocsm.cmd_list as cmd_list
    import ocsm.cmd_move as cmd_move
    import ocsm.cmd_sync as cmd_sync
    import ocsm.cmd_unarchive as cmd_unarchive
    import ocsm.common as common

    return cli, common, cmd_etd, cmd_export, cmd_import, cmd_list, cmd_move, cmd_sync, cmd_unarchive


@contextmanager
def captured_console():
    """Route every ocsm console into one ``StringIO`` (no colors, no wrapping)."""
    from rich.console import Console

    holders = modules()
    buffer = io.StringIO()
    fake = Console(file=buffer, width=400, legacy_windows=False, force_terminal=False, color_system=None)
    originals = [module.console for module in holders]
    for module in holders:
        module.console = fake
    try:
        yield buffer
    finally:
        for module, original in zip(holders, originals):
            module.console = original


@contextmanager
def interactive(answer: str):
    """Pretend a TTY is attached and answer every ``input()`` prompt with ``answer``."""
    holders = modules()
    saved_input = builtins.input
    flags = [(module, module.is_interactive) for module in holders if hasattr(module, "is_interactive")]
    for module, _ in flags:
        module.is_interactive = lambda: True
    builtins.input = lambda prompt="": answer
    try:
        yield
    finally:
        builtins.input = saved_input
        for module, flag in flags:
            module.is_interactive = flag


def invoke(args: list[str]) -> tuple:
    """Run ``ocsm <args>``; returns ``(click Result, console text)``."""
    from typer.testing import CliRunner

    with captured_console() as buffer:
        result = CliRunner().invoke(modules()[0].app, args)
    return result, buffer.getvalue()


def assert_ok(result, output: str, args: list[str]) -> None:
    assert result.exit_code == 0, f"{' '.join(args)} -> exit {result.exit_code}\n{output}"
