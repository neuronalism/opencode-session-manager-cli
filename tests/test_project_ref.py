"""A project reference whose folder is gone — ``--from`` / ``--project`` by directory.

``move project``, ``export project``, ``export-then-delete project`` and
``list session --project`` take a project id or a directory. A plain folder
keeps its id when it disappears (the id *is* the directory hash), but a VCS
project's id comes from its remote or its root commit and cannot be recomputed
from a path that no longer exists; the ``project`` / ``worktree`` rows that
were registered are the only record then.

Found by driving the real OpenCode 2.4.5 binary: after renaming a repository
folder, ``ocsm move project --from <old path> --to <new path>`` answered
"No sessions are attached to project <hash of the vanished path>" and the only
way through was to look the id up by hand.

Run: ``uv run python -I tests/test_project_ref.py``
"""

from __future__ import annotations

import os
import shutil
import subprocess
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


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def repo_with_commit(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    git(path, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    return path


def seed(db_path: Path, directory: Path, *session_ids: str) -> str:
    """Import one session per id into ``directory``; returns the registered project id."""
    conn = v2db.open_existing(db_path)
    try:
        resolved = queries.resolve_and_register(conn, directory)
        for session_id in session_ids:
            queries.insert_session_tree(
                conn, v2db.tree_payload(session_id), resolved=resolved, target_directory=directory
            )
        return resolved.id
    finally:
        conn.close()


def directories(db_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return dict(conn.execute("SELECT id, directory FROM session_v2").fetchall())
    finally:
        conn.close()


def test_move_accepts_a_repository_directory_that_no_longer_exists() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        seed(db_path, old, "ses_1")
        moved = workdir / "moved"
        old.rename(moved)
        result, output = cli.invoke(["--db", str(db_path), "move", "project", "--from", str(old), "--to", str(moved)])
        cli.assert_ok(result, output, ["move"])
        assert directories(db_path)["ses_1"] == str(moved).replace("\\", "/"), output
        assert "Project id changes" not in output, "the root commit is the identity, not the path"


def test_list_session_accepts_a_repository_directory_that_no_longer_exists() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        seed(db_path, old, "ses_1")
        old.rename(workdir / "moved")
        result, output = cli.invoke(["--db", str(db_path), "list", "session", "--project", str(old)])
        cli.assert_ok(result, output, ["list"])
        assert "ses_1" in output, output


def test_export_project_accepts_a_repository_directory_that_no_longer_exists() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        seed(db_path, old, "ses_1")
        old.rename(workdir / "moved")
        args = ["--db", str(db_path), "export", "project", "--from", str(old), "--to", str(workdir / "out"), "--dry-run"]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert "ses_1" in output, output


def test_export_then_delete_project_accepts_a_repository_directory_that_no_longer_exists() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        seed(db_path, old, "ses_1")
        old.rename(workdir / "moved")
        args = ["--db", str(db_path), "export-then-delete", "project", "--from", str(old),
                "--to", str(workdir / "out"), "--dry-run"]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert "ses_1" in output, output


def test_a_directory_nobody_registered_is_still_an_error() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        result, output = cli.invoke(["--db", str(db_path), "list", "session", "--project", str(workdir / "nowhere")])
        assert result.exit_code == 1 and "not found" in output, output


def test_reference_lookup_prefers_the_id_then_the_registry() -> None:
    with v2db.temp_db() as (conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        linked = workdir / "linked"
        git(old, "worktree", "add", "-q", "-b", "linked", str(linked))
        project_id = seed(db_path, old, "ses_1")
        queries.resolve_and_register(conn, linked)  # registers the worktree row, as OpenCode would
        stored = str(old).replace("\\", "/")
        assert queries.project_id_for_reference(conn, project_id) == project_id
        assert queries.project_id_for_reference(conn, str(old)) is None, \
            "a directory that still exists is left to pure resolution (the identity may have drifted since)"
        assert queries.project_id_for_reference(conn, str(workdir / "unregistered")) is None
        conn.close()
        os.rename(old, workdir / "gone")
        shutil.rmtree(linked)
        conn = v2db.open_existing(db_path)
        try:
            assert queries.project_id_for_reference(conn, stored) == project_id, \
                "the registered path still names the project once the folder is gone"
            assert queries.project_id_for_reference(conn, str(linked)) == project_id, \
                "so does a linked worktree of it that was removed"
        finally:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
