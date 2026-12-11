"""The ``Restore with:`` line ``ocsm export-then-delete`` prints must be a real command.

The hint is the only recovery instruction the user gets after a destructive
operation, so every test here copies the printed command line verbatim and
runs it through the real CLI: the deleted sessions have to come back.

Run: ``uv run python -I tests/test_etd_hint.py``
"""

from __future__ import annotations

import shlex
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
from runner import run_tests  # noqa: E402


def hint_command(output: str) -> list[str]:
    """``argv`` of the ``Restore with:`` line, quotes removed."""
    line = next(line for line in output.splitlines() if "Restore with:" in line)
    command = line.split("Restore with:", 1)[1].strip()
    return [part.strip('"') for part in shlex.split(command, posix=False)]


def rows(db_path: Path, session_id: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM session_v2 WHERE id = ? OR parent_id = ? ORDER BY id", (session_id, session_id)
        ).fetchall()
    finally:
        conn.close()


def placement(db_path: Path, session_id: str) -> list[tuple]:
    return [(r["id"], r["project_id"], r["directory"], r["path"], r["parent_id"]) for r in rows(db_path, session_id)]


def seed(db_path: Path, project: Path, *session_ids: str, parent_of: dict | None = None) -> str:
    """Import one tree per id into ``project``; returns the registered project id."""
    conn = v2db.open_existing(db_path)
    try:
        resolved = queries.resolve_and_register(conn, project)
        for session_id in session_ids:
            queries.insert_session_tree(
                conn, v2db.tree_payload(session_id, parent_id=(parent_of or {}).get(session_id)),
                resolved=resolved, target_directory=project,
            )
        return resolved.id
    finally:
        conn.close()


def test_restore_hint_names_the_real_import_options() -> None:
    import ocsm.cmd_etd as cmd_etd

    with cli.captured_console() as buffer:
        cmd_etd._etd_report(
            raw_paths=[Path("C:/out/ses_1.json")], md_paths=[], deleted_ids=["ses_1"],
            counts={"sessions": 1}, backup_path=Path("C:/out/opencode.db.bak.1"), problems=[],
            to_project=None, restore_directory=Path("D:/proj"),
        )
    assert hint_command(buffer.getvalue()) == [
        "ocsm", "import", "session", "--file", str(Path("C:/out/ses_1.json")), "--directory", str(Path("D:/proj")),
    ]


def test_hinted_command_restores_the_deleted_session() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project = workdir / "proj"
        project.mkdir()
        out = workdir / "backup dir"  # a space exercises the quoting
        project_id = seed(db_path, project, "ses_1")
        before = placement(db_path, "ses_1")
        with cli.interactive("ses_1"):
            deleted, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "session", "--from", "ses_1", "--to", str(out)]
            )
        cli.assert_ok(deleted, output, ["export-then-delete"])
        assert placement(db_path, "ses_1") == [], "the session must be gone before the restore"
        args = hint_command(output)
        restored, restore_output = cli.invoke(["--db", str(db_path), *args[1:]])
        cli.assert_ok(restored, restore_output, args)
        assert placement(db_path, "ses_1") == before, "the hinted command must put the session back where it was"
        assert placement(db_path, "ses_1")[0][1] == project_id


def test_hinted_command_restores_a_tree_with_subagents() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project = workdir / "proj"
        project.mkdir()
        out = workdir / "backup"
        seed(db_path, project, "ses_root", "ses_child", parent_of={"ses_child": "ses_root"})
        before = placement(db_path, "ses_root")
        with cli.interactive("ses_root"):
            deleted, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "session", "--from", "ses_root", "--to", str(out), "--tree"]
            )
        cli.assert_ok(deleted, output, ["export-then-delete"])
        assert placement(db_path, "ses_root") == []
        args = hint_command(output)
        assert args[1:4] == ["import", "project", "--from-dir"], args  # subagents ride along
        restored, restore_output = cli.invoke(["--db", str(db_path), *args[1:]])
        cli.assert_ok(restored, restore_output, args)
        assert placement(db_path, "ses_root") == before, "root and child must come back linked"


def test_hinted_command_restores_a_deleted_project() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project = workdir / "proj"
        project.mkdir()
        out = workdir / "backup"
        seed(db_path, project, "ses_p1", "ses_p2")
        before = placement(db_path, "ses_p1") + placement(db_path, "ses_p2")
        with cli.interactive(str(project)):
            deleted, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "project", "--from", str(project), "--to", str(out)]
            )
        cli.assert_ok(deleted, output, ["export-then-delete"])
        assert placement(db_path, "ses_p1") == [] and placement(db_path, "ses_p2") == []
        args = hint_command(output)
        restored, restore_output = cli.invoke(["--db", str(db_path), *args[1:]])
        cli.assert_ok(restored, restore_output, args)
        assert sorted(placement(db_path, "ses_p1") + placement(db_path, "ses_p2")) == sorted(before)


def test_restore_target_is_the_project_root_when_the_registered_checkout_is_gone() -> None:
    """``project.worktree`` can name a folder that was moved away before anything
    re-registered the project (seen with the real OpenCode 2.4.5 binary). The hint must
    not send the restore to the vanished path, nor into a subdirectory just because the
    newest session lives in one."""
    with v2db.temp_db() as (_conn, db_path, workdir):
        old = workdir / "old"  # a repository: its id survives the rename
        old.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=old, check=True, capture_output=True)
        git_identity = ["-c", "user.email=t@example.com", "-c", "user.name=t"]
        subprocess.run(["git", *git_identity, "commit", "-q", "--allow-empty", "-m", "init"], cwd=old, check=True, capture_output=True)
        (old / "sub").mkdir()
        conn = v2db.open_existing(db_path)
        resolved = queries.resolve_and_register(conn, old)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_root"), resolved=resolved, target_directory=old)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_sub"), resolved=resolved, target_directory=old / "sub")
        conn.close()
        moved = workdir / "moved"
        old.rename(moved)
        conn = sqlite3.connect(str(db_path))  # what the sessions look like after the folder moved
        conn.execute("UPDATE session_v2 SET directory = REPLACE(directory, ?, ?)", (str(old).replace("\\", "/"), str(moved).replace("\\", "/")))
        conn.commit()
        conn.close()
        with cli.interactive(str(moved)):
            deleted, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "project", "--from", str(moved), "--to", str(workdir / "backup")]
            )
        cli.assert_ok(deleted, output, ["export-then-delete"])
        args = hint_command(output)
        assert args[-2:] == ["--directory", str(moved)], args


def test_hinted_command_restores_a_project_with_subdirectories_in_place() -> None:
    """The whole point of the restore line: the project is back exactly as it was.

    OpenCode's session list only shows a session in the directory it was recorded in,
    so a subdirectory session restored to the project root would move in the UI
    (seen with the real 2.4.5 binary: the ``lib`` picker came back empty).
    """
    with v2db.temp_db() as (_conn, db_path, workdir):
        project = workdir / "project"
        project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=project, check=True, capture_output=True)
        identity = ["-c", "user.email=t@example.com", "-c", "user.name=t"]
        subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", "init"], cwd=project, check=True, capture_output=True)
        (project / "lib").mkdir()
        conn = v2db.open_existing(db_path)
        resolved = queries.resolve_and_register(conn, project)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_root"), resolved=resolved, target_directory=project)
        queries.insert_session_tree(conn, v2db.tree_payload("ses_lib"), resolved=resolved, target_directory=project / "lib")
        conn.close()
        before = placement(db_path, "ses_root") + placement(db_path, "ses_lib")
        assert [row[3] for row in before if row[0] == "ses_lib"] == ["lib"], "precondition: a subdirectory session is in play"
        with cli.interactive(str(project)):
            deleted, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "project", "--from", str(project), "--to", str(workdir / "backup")]
            )
        cli.assert_ok(deleted, output, ["export-then-delete"])
        assert placement(db_path, "ses_root") == [] and placement(db_path, "ses_lib") == []
        args = hint_command(output)
        restored, restore_output = cli.invoke(["--db", str(db_path), *args[1:]])
        cli.assert_ok(restored, restore_output, args)
        assert sorted(placement(db_path, "ses_root") + placement(db_path, "ses_lib")) == sorted(before), \
            f"the hinted command must put every session back where it was recorded:\n{restore_output}"


def test_to_project_export_restores_into_that_project() -> None:
    with v2db.temp_db() as (_conn, db_path, workdir):
        project = workdir / "proj"
        project.mkdir()
        home = workdir / "other"
        home.mkdir()
        seed(db_path, project, "ses_1")
        with cli.interactive("ses_1"):
            deleted, output = cli.invoke(
                ["--db", str(db_path), "export-then-delete", "session", "--from", "ses_1", "--to-project", str(home)]
            )
        cli.assert_ok(deleted, output, ["export-then-delete"])
        assert (home / ".opencode" / "raw_conversations" / "ses_1.json").is_file()
        args = hint_command(output)
        assert args[-2:] == ["--directory", str(home)], args
        restored, restore_output = cli.invoke(["--db", str(db_path), *args[1:]])
        cli.assert_ok(restored, restore_output, args)
        # A --to-project export is that project's export: the restore lands in it.
        assert placement(db_path, "ses_1")[0][2] == str(home).replace("\\", "/")


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
