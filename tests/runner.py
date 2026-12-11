"""Runner for the ocsm test scripts — plain ``test_*`` functions, stdlib only.

Every test file is its own entry point::

    uv run python -I tests/test_<name>.py

"""

from __future__ import annotations

import traceback


def run_tests(namespace: dict) -> int:
    """Call every ``test_*`` callable in ``namespace``; return the process exit code."""
    failures = 0
    for name, fn in sorted(namespace.items()):
        if not (name.startswith("test_") and callable(fn)):
            continue
        try:
            fn()
        except AssertionError as e:
            failures += 1
            print(f"FAIL {name}: {e}")
        except Exception:
            failures += 1
            print(f"ERROR {name}")
            traceback.print_exc()
        else:
            print(f"PASS {name}")
    print("all green" if not failures else f"{failures} failure(s)")
    return 1 if failures else 0
