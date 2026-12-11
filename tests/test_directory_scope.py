"""Scope by folder: ``export directory`` / ``list session --directory``, and the
refusal to pass a subdirectory where a project folder is expected.

OpenCode's session list shows a session only in the folder it was recorded in
(the TUI picker asks for ``project`` + ``subpath``). ``export project --from A/sub``
however exported the whole project A — ``A/sub`` belongs to A — which is never what
someone naming one folder meant, now that ``export directory`` exists. So every
option that means "a project" refuses a real subdirectory of a git/hg checkout and
names the two right commands. A checkout root — the main one or a linked worktree's
— is the project folder, and a plain directory is always a project of its own.

Run: ``uv run python -I tests/test_directory_scope.py``
"""

from __future__ import annotations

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


def checkout_of(repo: Path, path: Path) -> Path:
    """A second checkout without a remote: same root-commit project id."""
    subprocess.run(["git", "clone", "-q", "--no-local", str(repo), str(path)], check=True, capture_output=True)
    git(path, "remote", "remove", "origin")
    return path


def seed(db_path: Path, *sessions: tuple[str, Path], children: dict[str, str] | None = None) -> None:
    """Import one session per ``(id, directory)``; ``children`` maps a subagent to its parent."""
    conn = v2db.open_existing(db_path)
    try:
        for session_id, directory in sessions:
            resolved = queries.resolve_and_register(conn, directory)
            payload = v2db.tree_payload(session_id, parent_id=(children or {}).get(session_id))
            queries.insert_session_tree(conn, payload, resolved=resolved, target_directory=directory)
    finally:
        conn.close()


def ids(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[0] for row in conn.execute("SELECT id FROM session_v2")}
    finally:
        conn.close()


def project(workdir: Path) -> tuple[Path, Path, Path]:
    """A repository with ``sub`` and ``sub/inner``, each holding a session."""
    root = repo_with_commit(workdir / "project")
    inner = root / "sub" / "inner"
    inner.mkdir(parents=True)
    return root, root / "sub", inner


def listed_ids(output: str) -> set[str]:
    return {line.split("ID:", 1)[1].strip() for line in output.splitlines() if "ID:" in line}


# ---- export directory -------------------------------------------------------------------


def test_export_directory_exports_only_the_folder_named() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, inner = project(workdir)
        seed(db_path, ("ses_root", root), ("ses_sub", sub), ("ses_inner", inner))
        out = workdir / "out"
        result, output = cli.invoke(
            ["--db", str(db_path), "export", "directory", "--from", str(sub), "--to", str(out), "--format", "raw"]
        )
        cli.assert_ok(result, output, ["export", "directory"])
        assert {p.name for p in out.glob("*.json")} == {"ses_sub.json"}, output
        assert ids(db_path) == {"ses_root", "ses_sub", "ses_inner"}, "an export never touches the database"


def test_export_directory_follows_the_same_subagent_options_as_export_project() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        _root, sub, _inner = project(workdir)
        seed(db_path, ("ses_parent", sub), ("ses_child", sub), children={"ses_child": "ses_parent"})
        for extra, expected in (
            ([], {"ses_parent.json"}),
            (["--flat"], {"ses_parent.json", "ses_child.json"}),
            (["--tree"], {"ses_parent.json", "ses_child.json"}),  # the child nested under its root
        ):
            out = workdir / ("out" + "".join(extra))
            args = ["--db", str(db_path), "export", "directory", "--from", str(sub), "--to", str(out), "--format", "raw", *extra]
            result, output = cli.invoke(args)
            cli.assert_ok(result, output, args)
            assert {p.name for p in out.rglob("*.json")} == expected, (extra, output)
        assert (workdir / "out--tree" / "ses_parent" / "ses_child.json").is_file(), "--tree nests the child under its root"


def test_export_directory_works_for_a_folder_that_is_gone() -> None:
    """The sessions still say where they were recorded; the folder itself need not exist."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        _root, sub, _inner = project(workdir)
        seed(db_path, ("ses_sub", sub))
        shutil.rmtree(sub)
        out = workdir / "out"
        args = ["--db", str(db_path), "export", "directory", "--from", str(sub), "--to", str(out), "--format", "raw"]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert (out / "ses_sub.json").is_file(), output


def test_export_directory_dry_run_names_the_file_and_writes_nothing() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        _root, sub, _inner = project(workdir)
        seed(db_path, ("ses_sub", sub))
        out = workdir / "out"
        args = ["--db", str(db_path), "export", "directory", "--from", str(sub), "--to", str(out), "--dry-run"]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert "Would export to" in output and "ses_sub.md" in output, output
        assert not out.exists(), output


# ---- list session --directory ------------------------------------------------------------


def test_list_session_by_directory_shows_only_that_folder() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, inner = project(workdir)
        seed(db_path, ("ses_root", root), ("ses_sub", sub), ("ses_inner", inner))
        args = ["--db", str(db_path), "list", "session", "--directory", str(sub)]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert listed_ids(output) == {"ses_sub"}, output


def test_list_session_rejects_project_and_directory_together() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, _inner = project(workdir)
        seed(db_path, ("ses_sub", sub))
        result, output = cli.invoke(
            ["--db", str(db_path), "list", "session", "--project", str(root), "--directory", str(sub)]
        )
        assert result.exit_code == 1 and "mutually exclusive" in output, output


# ---- a subdirectory where a project folder is expected -------------------------------------


def test_export_project_refuses_a_subdirectory_and_names_both_commands() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, _inner = project(workdir)
        seed(db_path, ("ses_root", root), ("ses_sub", sub))
        out = workdir / "out"
        args = ["--db", str(db_path), "export", "project", "--from", str(sub), "--to", str(out), "--format", "raw"]
        result, output = cli.invoke(args)
        assert result.exit_code == 1, output
        assert "must be a project folder" in output, output
        assert f'ocsm export project --from "{root}"' in output, "the whole-project command, ready to run"
        assert f'ocsm export directory --from "{sub}"' in output, "the one-folder command, ready to run"
        assert not out.exists(), "a refused command writes nothing"


def test_export_project_accepts_the_checkout_root_and_a_linked_worktree_root() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, _sub, _inner = project(workdir)
        linked = workdir / "linked"
        git(root, "worktree", "add", "-q", "-b", "linked", str(linked))
        seed(db_path, ("ses_root", root), ("ses_linked", linked))
        for folder, expected in ((root, {"ses_root.json", "ses_linked.json"}), (linked, {"ses_root.json", "ses_linked.json"})):
            out = workdir / ("out-" + folder.name)
            args = ["--db", str(db_path), "export", "project", "--from", str(folder), "--to", str(out), "--format", "raw"]
            result, output = cli.invoke(args)
            cli.assert_ok(result, output, args)
            assert {p.name for p in out.glob("*.json")} == expected, output


def test_export_project_accepts_any_plain_directory() -> None:
    """A plain folder has no project above it: each directory is a project of its own."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        folder = plain(workdir / "folder")
        nested = plain(folder / "nested")
        seed(db_path, ("ses_nested", nested))
        out = workdir / "out"
        args = ["--db", str(db_path), "export", "project", "--from", str(nested), "--to", str(out), "--format", "raw"]
        result, output = cli.invoke(args)
        cli.assert_ok(result, output, args)
        assert [p.name for p in out.glob("*.json")] == ["ses_nested.json"], output


def test_list_session_project_refuses_a_subdirectory() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, _inner = project(workdir)
        seed(db_path, ("ses_sub", sub))
        result, output = cli.invoke(["--db", str(db_path), "list", "session", "--project", str(sub)])
        assert result.exit_code == 1 and "must be a project folder" in output, output
        assert f'ocsm list session --directory "{sub}"' in output, output


def test_export_then_delete_project_refuses_a_subdirectory_before_touching_anything() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        _root, sub, _inner = project(workdir)
        seed(db_path, ("ses_sub", sub))
        out = workdir / "out"
        args = ["--db", str(db_path), "export-then-delete", "project", "--from", str(sub), "--to", str(out)]
        result, output = cli.invoke(args)
        assert result.exit_code == 1 and "must be a project folder" in output, output
        assert ids(db_path) == {"ses_sub"} and not out.exists(), output


def test_move_project_refuses_subdirectories_on_both_sides() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, _inner = project(workdir)
        new = checkout_of(root, workdir / "new")
        (new / "sub").mkdir()
        seed(db_path, ("ses_root", root), ("ses_sub", sub))
        before = ids(db_path)
        for source, target in ((sub, new), (root, new / "sub")):
            result, output = cli.invoke(
                ["--db", str(db_path), "move", "project", "--from", str(source), "--to", str(target)]
            )
            assert result.exit_code == 1 and "must be a project folder" in output, (source, target, output)
        assert ids(db_path) == before
        assert not list(workdir.glob("*.bak.*")), "a refused move makes no backup"


def test_sync_project_refuses_a_subdirectory() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        root, sub, _inner = project(workdir)
        seed(db_path, ("ses_sub", sub))
        args = ["--db", str(db_path), "sync", "project", "--project", str(sub), "--yes"]
        result, output = cli.invoke(args)
        assert result.exit_code == 1 and "must be a project folder" in output, output
        assert not (sub / ".opencode").exists(), "nothing may be written into the subdirectory"
        assert f'ocsm sync project --project "{root}"' in output, output


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
