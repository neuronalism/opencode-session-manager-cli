"""``ocsm unarchive sessions`` — bring archived sessions back into the list.

OpenCode's archive is ``session_v2.time_archived``: a timestamp while the
session is archived, NULL while it is live, and the session list shows only
the live rows. A *subagent* is a session with a ``parent_id`` — OpenCode
never lists it on its own, it belongs to its root session — so the command
restores the non-subagent (root) rows by default, ``--include-subagents``
widens the set, and ``--agent`` / ``--by-agent`` narrow it.

Run: ``uv run python -I tests/test_unarchive.py``
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

import cli  # noqa: E402
import v2db  # noqa: E402
from ocsm import queries  # noqa: E402
from runner import run_tests  # noqa: E402

ROOT_BUILD = "ses_root_build"
ROOT_PLAN = "ses_root_plan"
CHILD = "ses_child_build"


def seed(db_path: Path, workdir: Path, *, archived: tuple[str, ...] = (ROOT_BUILD, ROOT_PLAN, CHILD)) -> str:
    """Insert two root sessions (agents ``build``/``plan``) and one ``build``
    subagent under the first root; archive ``archived``. Returns the project id."""
    project = workdir / "proj"
    project.mkdir(exist_ok=True)
    conn = v2db.open_existing(db_path)
    try:
        resolved = queries.resolve_and_register(conn, project)
        assert resolved.vcs_type is None, f"precondition: {project} is not inside a repository"
        for session_id, parent, agent in (
            (ROOT_BUILD, None, "build"),
            (ROOT_PLAN, None, "plan"),
            (CHILD, ROOT_BUILD, "build"),
        ):
            payload = v2db.tree_payload(session_id, parent_id=parent)
            payload["session"]["agent"] = agent
            queries.insert_session_tree(conn, payload, resolved=resolved, target_directory=project)
        if archived:
            placeholders = ",".join("?" * len(archived))
            conn.execute(
                f"UPDATE session_v2 SET time_archived = ? WHERE id IN ({placeholders})",
                (v2db.NOW, *archived),
            )
            conn.commit()
        return resolved.id
    finally:
        conn.close()


def archive_state(db_path: Path) -> dict[str, int | None]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[0]: row[1] for row in conn.execute("SELECT id, time_archived FROM session_v2")}
    finally:
        conn.close()


def project_archived(db_path: Path, project_id: str) -> int | None:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("SELECT time_archived FROM project WHERE id = ?", (project_id,)).fetchone()[0]
    finally:
        conn.close()


def run(db_path: Path, *args: str) -> tuple:
    return cli.invoke(["--db", str(db_path), "unarchive", "sessions", *args])


def test_list_shows_every_archived_session_with_its_kind() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--list")
        cli.assert_ok(result, output, ["--list"])
        for session_id in (ROOT_BUILD, ROOT_PLAN, CHILD):
            assert session_id in output, output
        assert "subagent" in output, output
        assert "root" in output, output
        assert "build" in output and "plan" in output, output
        assert archive_state(db_path)[ROOT_BUILD] == v2db.NOW, "--list must not write"


def test_unarchives_root_sessions_and_leaves_subagents_archived() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path)
        cli.assert_ok(result, output, [])
        state = archive_state(db_path)
        assert state[ROOT_BUILD] is None, state
        assert state[ROOT_PLAN] is None, state
        assert state[CHILD] == v2db.NOW, state
        assert "Unarchived 2 session(s)" in output, output


def test_include_subagents_restores_the_child_too() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--include-subagents")
        cli.assert_ok(result, output, ["--include-subagents"])
        assert all(value is None for value in archive_state(db_path).values())


def test_agent_filter_narrows_the_run() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--agent", "plan")
        cli.assert_ok(result, output, ["--agent", "plan"])
        state = archive_state(db_path)
        assert state[ROOT_PLAN] is None, state
        assert state[ROOT_BUILD] == v2db.NOW, state
        assert state[CHILD] == v2db.NOW, state


def test_agent_option_is_repeatable() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--agent", "build", "--agent", "plan")
        cli.assert_ok(result, output, ["--agent", "build", "--agent", "plan"])
        state = archive_state(db_path)
        assert state[ROOT_BUILD] is None and state[ROOT_PLAN] is None, state
        assert state[CHILD] == v2db.NOW, state


def test_unknown_agent_matches_nothing_and_writes_nothing() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--agent", "nope")
        cli.assert_ok(result, output, ["--agent", "nope"])
        assert "No archived sessions matched." in output, output
        assert archive_state(db_path)[ROOT_BUILD] == v2db.NOW


def test_dry_run_writes_nothing_and_creates_no_backup() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--dry-run")
        cli.assert_ok(result, output, ["--dry-run"])
        assert archive_state(db_path)[ROOT_BUILD] == v2db.NOW
        assert not list(db_path.parent.glob("opencode.db.bak.*")), "dry run must not back up"


def test_by_agent_prompts_and_restores_the_chosen_group() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        with cli.interactive("1"):  # groups are sorted: 1 = build, 2 = plan
            result, output = run(db_path, "--by-agent")
        cli.assert_ok(result, output, ["--by-agent"])
        assert "Archived sessions by agent" in output, output
        state = archive_state(db_path)
        assert state[ROOT_BUILD] is None, state
        assert state[ROOT_PLAN] == v2db.NOW, state
        assert state[CHILD] == v2db.NOW, state


def test_by_agent_cancel_writes_nothing() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        with cli.interactive(""):
            result, output = run(db_path, "--by-agent")
        cli.assert_ok(result, output, ["--by-agent"])
        assert "Nothing selected" in output, output
        assert archive_state(db_path)[ROOT_BUILD] == v2db.NOW


def test_by_agent_needs_a_tty() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path, "--by-agent")
        assert result.exit_code == 1, output
        assert "TTY" in output, output
        assert archive_state(db_path)[ROOT_BUILD] == v2db.NOW


def test_with_project_clears_the_project_archive_flag() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project_id = seed(db_path, workdir)
        conn = v2db.open_existing(db_path)
        try:
            conn.execute("UPDATE project SET time_archived = ? WHERE id = ?", (v2db.NOW, project_id))
            conn.commit()
        finally:
            conn.close()
        result, output = run(db_path, "--with-project")
        cli.assert_ok(result, output, ["--with-project"])
        assert project_archived(db_path, project_id) is None
        assert "project archive flags cleared: 1" in output, output


def test_without_with_project_the_project_flag_stays() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project_id = seed(db_path, workdir)
        conn = v2db.open_existing(db_path)
        try:
            conn.execute("UPDATE project SET time_archived = ? WHERE id = ?", (v2db.NOW, project_id))
            conn.commit()
        finally:
            conn.close()
        result, output = run(db_path)
        cli.assert_ok(result, output, [])
        assert project_archived(db_path, project_id) == v2db.NOW


def test_write_takes_a_backup_first() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        result, output = run(db_path)
        cli.assert_ok(result, output, [])
        backups = list(db_path.parent.glob("opencode.db.bak.*"))
        assert backups, "the write pipeline must leave a timestamped backup"
        assert "backup:" in output, output


def test_nothing_archived_is_not_an_error() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir, archived=())
        result, output = run(db_path)
        cli.assert_ok(result, output, [])
        assert "No archived sessions matched." in output, output


def test_refuses_a_newer_schema_before_writing() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        seed(db_path, workdir)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("ALTER TABLE session_v2 ADD COLUMN future_column text")
            conn.commit()
        finally:
            conn.close()
        result, output = run(db_path)
        assert result.exit_code == 1, output
        assert "refusing to write" in output, output
        assert archive_state(db_path)[ROOT_BUILD] == v2db.NOW, "nothing may be written"


if __name__ == "__main__":
    sys.exit(run_tests(dict(globals())))
