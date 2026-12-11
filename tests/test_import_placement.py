"""A project's sessions come back where they were recorded — not all at the project root.

OpenCode's session list shows a session only in the directory it was recorded in
(the TUI picker asks for ``project`` + ``subpath``), so ``export-then-delete project``
followed by its own ``Restore with:`` command used to move every subdirectory session
to the project root in the UI. ``import project`` and the ``sync project`` pull now
send a session back to its recorded folder while that folder still exists and still
belongs to the project being imported into; anything else lands in ``--directory``
as before. ``import session`` keeps meaning "exactly this directory".

Run: ``uv run python -I tests/test_import_placement.py``
"""

from __future__ import annotations

import json
import shutil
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


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def repo_with_commit(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    git(path, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    return path


def plain(path: Path) -> Path:
    path.mkdir()
    assert resolve_project(path).vcs_type is None, f"precondition: {path} is not inside a repository"
    return path


def seed(db_path: Path, *sessions: tuple[str, Path]) -> None:
    """Import one session per ``(id, directory)``, each resolved from its own directory."""
    conn = v2db.open_existing(db_path)
    try:
        for session_id, directory in sessions:
            resolved = queries.resolve_and_register(conn, directory)
            queries.insert_session_tree(conn, v2db.tree_payload(session_id), resolved=resolved, target_directory=directory)
    finally:
        conn.close()


def forget(db_path: Path, *session_ids: str) -> None:
    """Delete sessions from the database the way OpenCode's own delete would leave nothing."""
    conn = v2db.open_existing(db_path)
    try:
        for session_id in session_ids:
            queries.delete_session_tree_full(conn, session_id)
    finally:
        conn.close()


def placement(db_path: Path) -> dict[str, tuple[str, str, str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute("SELECT id, project_id, directory, path FROM session_v2 ORDER BY id")
        }
    finally:
        conn.close()


def native(path: Path) -> str:
    return str(path).replace("\\", "/")


def export_project(db_path: Path, project: Path, out: Path) -> None:
    result, output = cli.invoke(
        ["--db", str(db_path), "export", "project", "--from", str(project), "--to", str(out), "--format", "raw", "--flat"]
    )
    cli.assert_ok(result, output, ["export", "project"])
    assert len(list(out.glob("*.json"))) == len(placement(db_path)), "precondition: every session was exported"


def import_project(db_path: Path, out: Path, target: Path, *extra: str) -> tuple:
    return cli.invoke(["--db", str(db_path), "import", "project", "--from-dir", str(out), "--directory", str(target), *extra])


def repository(workdir: Path) -> tuple[Path, Path, Path]:
    """A repository with ``sub`` and ``sub/inner`` — the folders subdirectory sessions live in."""
    project = repo_with_commit(workdir / "project")
    inner = project / "sub" / "inner"
    inner.mkdir(parents=True)
    return project, project / "sub", inner


def test_project_import_returns_sessions_to_their_recorded_folders() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, inner = repository(workdir)
        seed(db_path, ("ses_root", project), ("ses_sub", sub), ("ses_inner", inner))
        before = placement(db_path)
        out = workdir / "raw"
        export_project(db_path, project, out)
        forget(db_path, "ses_root", "ses_sub", "ses_inner")
        result, output = import_project(db_path, out, project)
        cli.assert_ok(result, output, ["import", "project"])
        assert placement(db_path) == before, f"the project must come back as it was:\n{output}"


def test_dry_run_shows_where_each_session_returns() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, inner = repository(workdir)
        seed(db_path, ("ses_sub", sub))
        before = placement(db_path)
        out = workdir / "raw"
        export_project(db_path, project, out)
        forget(db_path, "ses_sub")
        result, output = import_project(db_path, out, project, "--dry-run")
        cli.assert_ok(result, output, ["import", "project"])
        assert native(sub) in output and "path: sub" in output, output
        assert placement(db_path) == {}, "--dry-run writes nothing"
        assert before, "precondition"


def test_a_recorded_folder_that_is_gone_sends_the_session_to_the_target() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, _inner = repository(workdir)
        seed(db_path, ("ses_sub", sub))
        out = workdir / "raw"
        export_project(db_path, project, out)
        forget(db_path, "ses_sub")
        shutil.rmtree(sub)
        result, output = import_project(db_path, out, project)
        cli.assert_ok(result, output, ["import", "project"])
        assert placement(db_path)["ses_sub"] == (resolve_project(project).id, native(project), ""), output


def test_sessions_of_another_project_land_in_the_target_directory() -> None:
    """Importing project X's sessions into project Y is a different thing than a restore."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, _inner = repository(workdir)
        seed(db_path, ("ses_root", project), ("ses_sub", sub))
        out = workdir / "raw"
        export_project(db_path, project, out)
        forget(db_path, "ses_root", "ses_sub")
        other = plain(workdir / "other")
        result, output = import_project(db_path, out, other)
        cli.assert_ok(result, output, ["import", "project"])
        assert placement(db_path) == {
            "ses_root": (resolve_project(other).id, native(other), ""),
            "ses_sub": (resolve_project(other).id, native(other), ""),
        }, output


def test_a_linked_worktree_session_returns_to_its_worktree() -> None:
    """On a real database almost every session of a project can live in a linked worktree."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, _sub, _inner = repository(workdir)
        linked = workdir / "linked"
        git(project, "worktree", "add", "-q", "-b", "linked", str(linked))
        seed(db_path, ("ses_main", project), ("ses_wt", linked))
        before = placement(db_path)
        assert before["ses_wt"] == (resolve_project(project).id, native(linked), ""), "precondition"
        out = workdir / "raw"
        export_project(db_path, project, out)
        forget(db_path, "ses_main", "ses_wt")
        result, output = import_project(db_path, out, project)
        cli.assert_ok(result, output, ["import", "project"])
        assert placement(db_path) == before, output


def test_single_session_import_lands_exactly_in_the_named_directory() -> None:
    """``import session`` is the explicit "put it here" command; only the project-level
    restore second-guesses the destination."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, _inner = repository(workdir)
        seed(db_path, ("ses_sub", sub))
        out = workdir / "raw"
        export_project(db_path, project, out)
        forget(db_path, "ses_sub")
        args = ["--db", str(db_path), "import", "session", "--file", str(out / "ses_sub.json"), "--directory", str(project)]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert placement(db_path)["ses_sub"] == (resolve_project(project).id, native(project), ""), output


def test_each_recorded_folder_is_resolved_once() -> None:
    """``Project.resolve`` shells out to git: once per folder, not once per session."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, inner = repository(workdir)
        seed(db_path, *[(f"ses_sub_{i}", sub) for i in range(4)], *[(f"ses_inner_{i}", inner) for i in range(4)])
        out = workdir / "raw"
        export_project(db_path, project, out)
        conn = v2db.open_existing(db_path)
        ids = [row[0] for row in conn.execute("SELECT id FROM session_v2")]
        conn.close()
        forget(db_path, *ids)

        real = queries.resolve_project
        calls: list[str] = []

        def counted(directory):
            calls.append(str(directory))
            return real(directory)

        queries.resolve_project = counted
        try:
            result, output = import_project(db_path, out, project)
        finally:
            queries.resolve_project = real
        cli.assert_ok(result, output, ["import", "project"])
        assert len(placement(db_path)) == 8, output
        distinct = {queries.comparable_path(path) for path in calls}
        assert len(calls) <= len(distinct) + 2, f"{len(calls)} resolutions for {len(distinct)} folders: {calls}"


def test_sync_pull_returns_a_session_to_its_recorded_folder() -> None:
    """An older folder state pulled back by ``sync project`` is a restore too."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        project, sub, _inner = repository(workdir)
        seed(db_path, ("ses_root", project), ("ses_sub", sub))
        before = placement(db_path)
        args = ["--db", str(db_path), "sync", "project", "--project", str(project), "--yes"]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        raw = project / ".opencode" / "raw_conversations"
        assert (raw / "ses_sub.json").is_file(), "precondition: the first sync pushed the subdirectory session"
        # The session vanishes from the database and from the sync's memory; the folder keeps it.
        forget(db_path, "ses_sub")
        manifest_path = project / ".opencode" / ".ocsm-sync.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["sessions"].pop("ses_sub")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert placement(db_path) == before, f"the pulled session must return to its folder:\n{output}"


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
