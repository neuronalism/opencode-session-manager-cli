"""``ocsm move project`` — where does each session land?

The TUI session picker lists ``project`` + ``subpath`` with exact equality on
``session_v2.path`` (OpenCode 2.4.5 ``dialog-session-list.tsx:65-74``,
``session/store.ts:169``), so the subdirectory a session belongs to is part of
OpenCode's model. A move therefore keeps every session in the relative
subdirectory it was recorded in — ``<to>/<path>`` — and only drops to the
target root when that subdirectory does not exist there (a deleted folder, or
a linked worktree with no counterpart): still visible, never dangling on a
path nobody can open. Moving a folder onto itself changes nothing.

A linked worktree is another checkout of the same project, not a subdirectory
of it: while its directory still resolves to the project, its sessions stay
exactly where they are.

Run: ``uv run python -I tests/test_move.py``
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

import cli  # noqa: E402
import v2db  # noqa: E402
from ocsm import queries  # noqa: E402
from ocsm.projectid import resolve_project  # noqa: E402
from runner import run_tests  # noqa: E402


def directory_hash(path: Path) -> str:
    return hashlib.sha1(f"directory:{os.path.realpath(os.path.abspath(path))}".encode("utf-8")).hexdigest()


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def repo_with_commit(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    git(path, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    return path


def checkout_of(repo: Path, path: Path) -> Path:
    """A second checkout of ``repo`` without a remote: same root-commit project id.

    Only VCS projects have subdirectory sessions — a plain folder has no root,
    every directory under it is a project of its own (its own path hash) — so
    the subdirectory scenarios need repositories.
    """
    subprocess.run(["git", "clone", "-q", "--no-local", str(repo), str(path)], check=True, capture_output=True)
    git(path, "remote", "remove", "origin")
    return path


def repo_without_commit(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    return path


def plain(path: Path) -> Path:
    path.mkdir()
    assert resolve_project(path).vcs_type is None, f"precondition: {path} is not inside a repository"
    return path


def seed(db_path: Path, *sessions: tuple[str, Path]) -> str:
    """Import one session per ``(id, directory)``, each resolved from its own
    directory the way ``ocsm import --directory`` would; returns the first
    session's project id."""
    conn = v2db.open_existing(db_path)
    try:
        first = None
        for session_id, directory in sessions:
            resolved = queries.resolve_and_register(conn, directory)
            first = first or resolved.id
            queries.insert_session_tree(conn, v2db.tree_payload(session_id), resolved=resolved, target_directory=directory)
        return first
    finally:
        conn.close()


def placement(db_path: Path) -> dict[str, tuple[str, str, str]]:
    """``{session_id: (project_id, directory, path)}`` for every session."""
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute("SELECT id, project_id, directory, path FROM session_v2 ORDER BY id")
        }
    finally:
        conn.close()


def native(directory: Path) -> str:
    return str(directory).replace("\\", "/")


def move(db_path: Path, source: Path, target: Path, *extra: str) -> tuple:
    return cli.invoke(["--db", str(db_path), "move", "project", "--from", str(source), "--to", str(target), *extra])


def test_move_keeps_sessions_in_their_relative_subdirectories() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        (old / "src").mkdir()
        (old / "docs").mkdir()
        new = checkout_of(old, workdir / "new")
        (new / "src").mkdir()  # "docs" did not come along
        seed(db_path, ("ses_root", old), ("ses_src", old / "src"), ("ses_docs", old / "docs"))
        result, output = move(db_path, old, new)
        cli.assert_ok(result, output, ["move"])
        project_id = resolve_project(new).id
        assert placement(db_path) == {
            "ses_root": (project_id, native(new), ""),
            "ses_src": (project_id, native(new / "src"), "src"),     # same relative subdirectory as before
            "ses_docs": (project_id, native(new), ""),               # its folder is gone at the target → root
        }, output
        assert "Subdirectories: 1 session(s) keep theirs, 1 move to the target root" in output, output


def test_move_to_the_same_directory_changes_nothing() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        (old / "src").mkdir()
        seed(db_path, ("ses_root", old), ("ses_src", old / "src"))
        before = placement(db_path)
        assert before["ses_src"][2] == "src", "precondition: a subdirectory session is in play"
        result, output = move(db_path, old, old)
        cli.assert_ok(result, output, ["move"])
        assert "Nothing to do" in output, output
        assert placement(db_path) == before, "a move onto the same directory must not flatten anything"
        assert not list(workdir.glob("*.bak.*")), "nothing to do means no backup either"


def test_move_dry_run_writes_nothing() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        new = checkout_of(old, workdir / "new")
        (old / "src").mkdir()
        (new / "src").mkdir()
        seed(db_path, ("ses_root", old), ("ses_src", old / "src"))
        before = placement(db_path)
        result, output = move(db_path, old, new, "--dry-run")
        cli.assert_ok(result, output, ["move"])
        assert native(new / "src") in output and "src" in output, output  # the plan shows the kept subdirectory
        assert placement(db_path) == before
        assert not list(workdir.glob("*.bak.*")), "--dry-run must not create a backup"


def test_move_never_escapes_the_target_root() -> None:
    """A ``path`` that is not a plain relative subdirectory lands at the root instead of naming some other folder."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = plain(workdir / "old")
        new = plain(workdir / "new")
        outside = plain(workdir / "outside")  # would be "<old>/../outside"
        sessions = [("ses_dotdot", old), ("ses_abs", old), ("ses_dot", old), ("ses_slash", old)]
        seed(db_path, *sessions)
        conn = v2db.open_existing(db_path)
        conn.executemany(
            "UPDATE session_v2 SET path = ? WHERE id = ?",
            [("../outside", "ses_dotdot"), ("/outside", "ses_abs"), (".", "ses_dot"), ("/", "ses_slash")],
        )
        conn.commit()
        conn.close()
        result, output = move(db_path, old, new)   # "<old>/../outside" exists: nothing may be filed there
        cli.assert_ok(result, output, ["move"])
        new_id = resolve_project(new).id
        after = placement(db_path)
        for session_id, _ in sessions:
            assert after[session_id] == (new_id, native(new), ""), (session_id, after[session_id])


def test_move_reports_a_changed_project_id() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = plain(workdir / "old")
        new = plain(workdir / "new")
        seed(db_path, ("ses_1", old))
        result, output = move(db_path, old, new)
        cli.assert_ok(result, output, ["move"])
        assert placement(db_path)["ses_1"][0] == directory_hash(new)
        assert f"Project id changes: {directory_hash(old)} -> {directory_hash(new)}" in output, output


def test_move_keeps_the_id_of_a_repository_with_a_commit() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_with_commit(workdir / "old")
        new = checkout_of(old, workdir / "new")
        seed(db_path, ("ses_1", old))
        old_id = placement(db_path)["ses_1"][0]
        result, output = move(db_path, old, new)
        cli.assert_ok(result, output, ["move"])
        assert placement(db_path)["ses_1"][0] == old_id, "the root-commit id does not depend on the folder"
        assert "Project id changes" not in output, output


def test_move_of_an_unborn_repository_re_files_sessions_under_the_new_hash() -> None:
    """A commitless repository is identified by its path: after the move the sessions carry the new path's hash."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = repo_without_commit(workdir / "old")
        new = repo_without_commit(workdir / "new")
        seed(db_path, ("ses_1", old))
        assert placement(db_path)["ses_1"][0] == directory_hash(old)
        result, output = move(db_path, old, new)
        cli.assert_ok(result, output, ["move"])
        assert placement(db_path)["ses_1"] == (directory_hash(new), native(new), ""), output


def worktree_project(workdir: Path) -> tuple[Path, Path]:
    """A repository with a linked worktree, both with a ``docs`` folder."""
    main = repo_with_commit(workdir / "main")
    linked = workdir / "linked"
    git(main, "worktree", "add", "-q", "-b", "linked", str(linked))
    (linked / "docs").mkdir()
    (main / "docs").mkdir()
    return main, linked


def test_move_onto_itself_leaves_linked_worktree_sessions_alone() -> None:
    """A linked worktree is another checkout of the same project, not a subdirectory of it.

    Found with the real OpenCode 2.4.5 binary: a move onto the same folder
    dragged the worktree's sessions into the main checkout, so "a move onto
    the same directory changes nothing" was false for every repository that
    has worktree sessions.
    """
    with v2db.temp_db() as (_conn, db_path, workdir):
        main, linked = worktree_project(workdir)
        seed(db_path, ("ses_main", main), ("ses_wt_root", linked), ("ses_wt_docs", linked / "docs"))
        before = placement(db_path)
        assert before["ses_wt_docs"] == (resolve_project(main).id, native(linked / "docs"), "docs"), \
            "precondition: the worktree session sits in the worktree's docs/ with path 'docs'"
        result, output = move(db_path, main, main)
        cli.assert_ok(result, output, ["move"])
        assert "Nothing to do" in output, output
        assert placement(db_path) == before, "a move onto the same folder must not pull worktree sessions out of their worktree"
        assert not list(workdir.glob("*.bak.*")), "nothing to do means no backup either"


def test_move_to_another_checkout_leaves_a_live_worktree_alone() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        main, linked = worktree_project(workdir)
        new = checkout_of(main, workdir / "new")
        seed(db_path, ("ses_main", main), ("ses_wt_root", linked), ("ses_wt_docs", linked / "docs"))
        before = placement(db_path)
        result, output = move(db_path, main, new)
        cli.assert_ok(result, output, ["move"])
        after = placement(db_path)
        assert after["ses_main"] == (before["ses_main"][0], native(new), ""), output
        for session_id in ("ses_wt_root", "ses_wt_docs"):
            assert after[session_id] == before[session_id], (session_id, after[session_id])
        assert "Not moved" in output and "linked worktree" in output, \
            f"the plan must say what was left where:\n{output}"


def test_move_rescues_worktree_sessions_once_the_worktree_is_gone() -> None:
    """A worktree directory that no longer exists cannot keep anything: its sessions
    fall back to the target, keeping their relative subdirectory like any other."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        main, linked = worktree_project(workdir)
        seed(db_path, ("ses_main", main), ("ses_wt_root", linked), ("ses_wt_docs", linked / "docs"))
        git(main, "worktree", "remove", "--force", str(linked))
        assert not linked.exists(), "precondition: the worktree directory is gone"
        result, output = move(db_path, main, main)
        cli.assert_ok(result, output, ["move"])
        main_id = resolve_project(main).id
        assert placement(db_path) == {
            "ses_main": (main_id, native(main), ""),
            "ses_wt_root": (main_id, native(main), ""),
            "ses_wt_docs": (main_id, native(main / "docs"), "docs"),
        }, output


def test_move_resolves_each_directory_once() -> None:
    """``Project.resolve`` shells out to git, so it must run once per directory, not once
    per session: on a real database (2162 sessions in one linked worktree) the per-session
    lookup kept a same-directory dry-run busy for minutes."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        main, linked = worktree_project(workdir)
        seed(db_path, *[(f"ses_main_{i}", main) for i in range(4)], *[(f"ses_wt_{i}", linked) for i in range(4)])
        import ocsm.cmd_move as cmd_move

        real = cmd_move.resolve_project
        calls: list[str] = []

        def counted(directory):
            calls.append(str(directory))
            return real(directory)

        cmd_move.resolve_project = counted
        try:
            result, output = move(db_path, main, main)
        finally:
            cmd_move.resolve_project = real
        cli.assert_ok(result, output, ["move"])
        distinct = {queries.comparable_path(path) for path in calls}
        assert len(calls) <= len(distinct) + 2, \
            f"{len(calls)} resolutions for {len(distinct)} directories: {calls}"


def test_move_refuses_a_missing_target_directory() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = plain(workdir / "old")
        seed(db_path, ("ses_1", old))
        result, output = move(db_path, old, workdir / "nowhere")
        assert result.exit_code == 1 and "does not exist" in output, output


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
