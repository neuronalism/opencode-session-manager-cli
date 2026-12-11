"""Path-form tests for ``ocsm.projectid`` — plain script, stdlib only.

Run: ``uv run python -I tests/test_projectid.py``

The root-case assertion pins the Bun reality of OpenCode's ``subpath``:
OpenCode runs on Bun, where ``path.relative(a, a)`` returns ``""`` (Node
returns ``"."``), and the TUI session picker lists ``project`` + ``subpath``
with exact equality on ``session_v2.path`` (the ``opencode session list`` CLI
filters by project only) — so a root session must store ``""``, never ``"."``
(verified against a live 2.2.6 database and its API; see the 2026-11-15
compatibility audit; filter re-checked against 2.4.5).
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ocsm.projectid import ResolvedProject, relative_subpath  # noqa: E402
from ocsm.queries import placement  # noqa: E402


def test_root_maps_to_empty_string() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        got = relative_subpath(tmp, tmp)
        assert got == "", f"root must map to '' (Bun path.relative), got {got!r}"


def test_subdirectory_stays_relative() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sub = Path(tmp, "sub")
        sub.mkdir()
        assert relative_subpath(tmp, sub) == "sub"
        nested = Path(sub, "dir")
        nested.mkdir()
        assert relative_subpath(tmp, nested) == "sub/dir"


def test_placement_uses_bun_root_form() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        resolved = ResolvedProject(id="x", directory=tmp, canonical=tmp)
        place = placement(resolved, tmp)
        assert place["path"] == "", f"placement at project root must be '', got {place['path']!r}"
        assert place["directory"] == str(Path(tmp)).replace("\\", "/")


def main() -> int:
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                failures += 1
                print(f"FAIL {name}: {e}")
    print("all green" if not failures else f"{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
