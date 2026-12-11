"""Schema-drift policy: reads warn, writes refuse.

``check_v2_schema`` used to look for *missing* columns only. ocsm's SQL names
every column it touches, so a column a newer OpenCode adds does not break a
statement — but nobody learned about the drift, and a raw export → delete →
import round trip would silently reset the unknown columns to their defaults.

Policy (decided 2026-12-06):

- a missing column stays fatal for everything;
- an unknown column is *reported* for readers — ``list`` / ``export`` /
  ``verify`` / ``--dry-run`` are the rescue channel and keep working — and
  *fatal* for writers (``import`` / ``move`` / ``sync`` / ``export-then-delete``),
  before the command takes a backup, exports anything or asks for confirmation;
- the storage-layer write primitives enforce it themselves, like they do
  ``PRAGMA foreign_keys``, so no caller can bypass the gate.

Run: ``uv run python -I tests/test_schema_check.py``
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

import cli  # noqa: E402
import v2db  # noqa: E402
from ocsm import queries  # noqa: E402
from ocsm.common import export_sessions  # noqa: E402
from runner import run_tests  # noqa: E402

DRIFT = "future_column"


@contextmanager
def drifted_db(*, with_session: bool = False):
    """A 2.4.5 database after a newer OpenCode added a column to ``session_v2``.

    The session (when asked for) is imported *before* the column appears, like
    rows that predate a real upgrade. Yields ``(conn, db_path, workdir, project_dir)``.
    """
    with v2db.temp_db() as (conn, db_path, workdir):
        project = None
        if with_session:
            project = workdir / "proj"
            project.mkdir()
            resolved = queries.resolve_and_register(conn, project)
            queries.insert_session_tree(conn, v2db.tree_payload("ses_1"), resolved=resolved, target_directory=project)
        conn.execute(f"ALTER TABLE session_v2 ADD COLUMN {DRIFT} text")
        conn.commit()
        yield conn, db_path, workdir, project


def session_rows(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM session_v2 ORDER BY id")]
    finally:
        conn.close()


def payload_file(workdir: Path, session_id: str = "ses_new") -> Path:
    """A raw export on disk, importable through ``import session`` / ``import project``."""
    folder = workdir / "payloads"
    folder.mkdir(exist_ok=True)
    path = folder / f"{session_id}.json"
    path.write_text(json.dumps(v2db.tree_payload(session_id), indent=2), encoding="utf-8")
    return path


def test_unknown_columns_are_reported_not_fatal_for_readers() -> None:
    with drifted_db() as (conn, _db_path, _workdir, _project):
        notes = queries.check_v2_schema(conn)
        assert len(notes) == 1 and "session_v2" in notes[0] and DRIFT in notes[0], notes


def test_matching_schema_reports_nothing() -> None:
    with v2db.temp_db() as (conn, _db_path, _workdir):
        assert queries.check_v2_schema(conn) == []
        assert queries.check_v2_schema(conn, strict=True) == []


def test_missing_columns_still_refuse_everything() -> None:
    with v2db.temp_db() as (conn, _db_path, _workdir):
        conn.execute("ALTER TABLE session_v2 DROP COLUMN share_url")
        conn.commit()
        for strict in (False, True):
            try:
                queries.check_v2_schema(conn, strict=strict)
            except queries.OcsmError as e:
                assert "share_url" in str(e), str(e)
            else:
                raise AssertionError(f"strict={strict}: a missing column must be fatal")


def test_writes_refuse_a_drifted_schema_before_touching_anything() -> None:
    with drifted_db(with_session=True) as (conn, _db_path, workdir, _project):
        target = workdir / "target"
        target.mkdir()
        to_target = queries.resolve_project(target)
        before = [dict(row) for row in conn.execute("SELECT * FROM session_v2").fetchall()]

        attempts = {
            "insert": lambda: queries.insert_session_tree(
                conn, v2db.tree_payload("ses_new"), resolved=to_target, target_directory=target
            ),
            "move": lambda: queries.move_session(conn, "ses_1", resolved=to_target, target_directory=target),
            "delete": lambda: queries.delete_session_tree_full(conn, "ses_1"),
        }
        for name, attempt in attempts.items():
            try:
                attempt()
            except queries.OcsmError as e:
                assert DRIFT in str(e) and "refus" in str(e), f"{name}: {e}"
            else:
                raise AssertionError(f"{name}: must refuse a drifted schema")
        assert [dict(row) for row in conn.execute("SELECT * FROM session_v2").fetchall()] == before, "nothing may change"
        assert queries.session_row(conn, "ses_new") is None


def test_reads_keep_working_on_a_drifted_schema() -> None:
    with drifted_db(with_session=True) as (conn, _db_path, workdir, _project):
        assert queries.session_row(conn, "ses_1") is not None
        assert [row["id"] for row in queries.list_sessions(conn)] == ["ses_1"]
        assert len(queries.session_messages(conn, "ses_1")) == 2
        assert queries.verify_database(conn, ["ses_1"]) == []
        paths = export_sessions(conn, [queries.session_row(conn, "ses_1")], to=workdir / "out", to_project=None,
                                fmt="raw", tree=False, thinking=True, tool_calls="info")
        assert paths[0].is_file()


def test_cli_reads_warn_and_succeed() -> None:
    with drifted_db(with_session=True) as (_conn, db_path, workdir, _project):
        commands = (
            ["list", "project"],
            ["verify"],
            ["export", "session", "--from", "ses_1", "--format", "raw", "--to", str(workdir / "out")],
        )
        for args in commands:
            result, output = cli.invoke(["--db", str(db_path), *args])
            cli.assert_ok(result, output, args)
            assert "Warning" in output and DRIFT in output, f"{args}: the drift must be announced\n{output}"
        assert (workdir / "out" / "ses_1.json").is_file()


def test_cli_dry_runs_still_work() -> None:
    with drifted_db(with_session=True) as (_conn, db_path, workdir, project):
        target = workdir / "target"
        target.mkdir()
        payload = payload_file(workdir)
        commands = (
            ["import", "session", "--file", str(payload), "--directory", str(target), "--dry-run"],
            ["move", "project", "--from", str(project), "--to", str(target), "--dry-run"],
            ["sync", "project", "--project", str(project), "--dry-run"],
        )
        for args in commands:
            result, output = cli.invoke(["--db", str(db_path), *args])
            cli.assert_ok(result, output, args)
        assert not list(workdir.glob("*.bak.*")), "dry runs never back up"


def test_cli_writes_are_refused_before_the_backup() -> None:
    with drifted_db(with_session=True) as (_conn, db_path, workdir, project):
        target = workdir / "target"
        target.mkdir()
        payload = payload_file(workdir)
        commands = (
            ["import", "session", "--file", str(payload), "--directory", str(target)],
            ["import", "project", "--from-dir", str(payload.parent), "--directory", str(target)],
            ["move", "project", "--from", str(project), "--to", str(target)],
        )
        for args in commands:
            result, output = cli.invoke(["--db", str(db_path), *args])
            assert result.exit_code == 1, f"{args}: exit {result.exit_code}\n{output}"
            assert DRIFT in output and "refus" in output, f"{args}: the refusal must name the column\n{output}"
        assert [row["id"] for row in session_rows(db_path)] == ["ses_1"], "nothing may be imported or moved"
        assert not list(workdir.glob("*.bak.*")), "a refused command must not even create a backup"


def test_export_then_delete_is_refused_before_exporting() -> None:
    with drifted_db(with_session=True) as (_conn, db_path, workdir, _project):
        out = workdir / "out"
        with cli.interactive("ses_1"):
            result, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "session", "--from", "ses_1", "--to", str(out)]
            )
        assert result.exit_code == 1, output
        assert DRIFT in output and "refus" in output, output
        assert [row["id"] for row in session_rows(db_path)] == ["ses_1"], "nothing may be deleted"
        assert not out.exists(), "no export is written for a delete that cannot happen"


def test_sync_is_refused_before_touching_the_folder() -> None:
    with drifted_db(with_session=True) as (_conn, db_path, _workdir, project):
        result, output = cli.invoke(["--db", str(db_path), "sync", "project", "--project", str(project), "-y"])
        assert result.exit_code == 1, output
        assert DRIFT in output and "refus" in output, output
        assert not (project / ".opencode").exists(), "nothing may be pushed into the project folder"


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
