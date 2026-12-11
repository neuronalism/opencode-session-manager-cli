"""Project / worktree registration against OpenCode 2.4.5 ``Project.persist``.

``project.ts:188`` — ``if (!project.vcs) return project`` — a plain directory
gets its ``project`` row and nothing else. Only VCS projects register
``worktree`` rows: the canonical checkout (``strategy`` NULL), plus the linked
worktree with strategy ``git`` when resolving from a non-main checkout
(``project.ts:189-260``). ocsm must write the same rows, because OpenCode reads
the table back through ``worktree.list``.

Run: ``uv run python -I tests/test_registry.py``
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

import v2db  # noqa: E402
from ocsm import queries  # noqa: E402
from ocsm.projectid import resolve_project, to_storage_path  # noqa: E402
from runner import run_tests  # noqa: E402


def worktree_rows(conn, project_id: str) -> list[tuple[str, str | None]]:
    rows = conn.execute(
        "SELECT directory, strategy FROM worktree WHERE project_id = ? ORDER BY directory", (project_id,)
    ).fetchall()
    return [(row["directory"], row["strategy"]) for row in rows]


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def fresh_repo(path: Path) -> Path:
    """An origin-less repository with a single empty commit on HEAD."""
    path.mkdir()
    git(path, "init", "-q")
    git(path, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    return path


def plain_directory(path: Path) -> Path:
    """A directory OpenCode resolves without a VCS (fails loudly inside a repository)."""
    path.mkdir()
    resolved = resolve_project(path)
    assert resolved.vcs_type is None, f"precondition: {path} resolved to a {resolved.vcs_type} project"
    return path


def test_plain_directory_gets_no_worktree_row() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = plain_directory(workdir / "plain")
        resolved = queries.resolve_and_register(conn, target)
        assert conn.execute("SELECT COUNT(*) FROM project WHERE id = ?", (resolved.id,)).fetchone()[0] == 1, \
            "the project row must still be registered"
        assert worktree_rows(conn, resolved.id) == [], \
            f"plain directory must not get worktree rows, got {worktree_rows(conn, resolved.id)}"


def test_existing_worktree_row_of_a_plain_directory_is_left_alone() -> None:
    """A row some older ocsm release wrote stays: ocsm does not delete data it did not write."""
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = plain_directory(workdir / "plain")
        resolved = resolve_project(target)
        conn.execute(
            "INSERT INTO project (id, worktree, vcs, time_created, time_updated, time_active, sandboxes)"
            " VALUES (?, ?, NULL, 1, 1, 1, '[]')",
            (resolved.id, to_storage_path(resolved.canonical)),
        )
        conn.execute(
            "INSERT INTO worktree (project_id, directory, strategy, time_created) VALUES (?, ?, NULL, 1)",
            (resolved.id, to_storage_path(resolved.canonical)),
        )
        conn.commit()
        queries.resolve_and_register(conn, target)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_plain"), resolved=resolved, target_directory=target)
        assert worktree_rows(conn, resolved.id) == [(to_storage_path(resolved.canonical), None)]


def test_import_into_a_plain_directory_leaves_no_worktree_row() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = plain_directory(workdir / "plain")
        resolved = queries.resolve_and_register(conn, target)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_plain"), resolved=resolved, target_directory=target)
        assert queries.session_row(conn, "ses_plain") is not None, "precondition: the import landed"
        assert worktree_rows(conn, resolved.id) == [], \
            f"import into a plain directory must not register a worktree, got {worktree_rows(conn, resolved.id)}"


def test_git_repository_registers_only_its_canonical_checkout() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        repo = fresh_repo(workdir / "repo")
        resolved = queries.resolve_and_register(conn, repo)
        assert resolved.vcs_type == "git"
        assert worktree_rows(conn, resolved.id) == [(to_storage_path(resolved.canonical), None)]


def test_linked_worktree_registers_with_git_strategy() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        repo = fresh_repo(workdir / "repo")
        linked = workdir / "linked"
        git(repo, "worktree", "add", "-q", "-b", "linked", str(linked))
        resolved = queries.resolve_and_register(conn, linked)
        assert resolved.directory != resolved.canonical, "precondition: resolved from the linked worktree"
        rows = worktree_rows(conn, resolved.id)
        assert (to_storage_path(resolved.canonical), None) in rows, rows
        assert (to_storage_path(resolved.directory), "git") in rows, rows
        assert len(rows) == 2, rows


def canonical_directory(conn, project_id: str) -> str:
    return conn.execute("SELECT worktree FROM project WHERE id = ?", (project_id,)).fetchone()[0]


def test_canonical_directory_is_replaced_once_the_previous_one_is_gone() -> None:
    """``Project.persist`` (project.ts:160-171): "Clones share a project ID; only replace a
    canonical directory that is gone." Found with the real OpenCode 2.4.5 binary: after a
    folder was really moved, ocsm left ``project.worktree`` on the vanished path until
    OpenCode itself happened to resolve the project again."""
    with v2db.temp_db() as (conn, _db_path, workdir):
        repo = fresh_repo(workdir / "repo")
        before = queries.resolve_and_register(conn, repo)
        moved = workdir / "moved"
        repo.rename(moved)
        after = queries.resolve_and_register(conn, moved)
        assert after.id == before.id, "precondition: the root commit is the identity"
        assert canonical_directory(conn, after.id) == to_storage_path(after.canonical)
        assert (to_storage_path(after.canonical), None) in worktree_rows(conn, after.id), "the new checkout is registered too"


def test_canonical_directory_stays_while_the_previous_one_exists() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        repo = fresh_repo(workdir / "repo")
        first = queries.resolve_and_register(conn, repo)
        checkout = workdir / "checkout"
        subprocess.run(["git", "clone", "-q", "--no-local", str(repo), str(checkout)], check=True, capture_output=True)
        git(checkout, "remote", "remove", "origin")
        second = queries.resolve_and_register(conn, checkout)
        assert second.id == first.id, "precondition: two checkouts, one project"
        assert canonical_directory(conn, first.id) == to_storage_path(first.canonical), \
            "a second checkout does not take over a canonical directory that still exists"


def test_registering_an_archived_project_unarchives_it() -> None:
    """``Project.persist`` clears ``time_archived`` (project.ts:173-178): a project that gets
    sessions again is an active project."""
    with v2db.temp_db() as (conn, _db_path, workdir):
        repo = fresh_repo(workdir / "repo")
        resolved = queries.resolve_and_register(conn, repo)
        conn.execute("UPDATE project SET time_archived = 5 WHERE id = ?", (resolved.id,))
        conn.commit()
        queries.resolve_and_register(conn, repo)
        assert conn.execute("SELECT time_archived FROM project WHERE id = ?", (resolved.id,)).fetchone()[0] is None


def test_move_into_a_plain_directory_leaves_no_worktree_row() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        source = plain_directory(workdir / "source")
        target = plain_directory(workdir / "target")
        from_source = queries.resolve_and_register(conn, source)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_moved"), resolved=from_source, target_directory=source)
        to_target = queries.resolve_and_register(conn, target)
        queries.move_session(conn, "ses_moved", resolved=to_target, target_directory=target)
        assert queries.session_row(conn, "ses_moved")["project_id"] == to_target.id, "precondition: session moved"
        assert worktree_rows(conn, to_target.id) == [], \
            f"move into a plain directory must not register a worktree, got {worktree_rows(conn, to_target.id)}"


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
