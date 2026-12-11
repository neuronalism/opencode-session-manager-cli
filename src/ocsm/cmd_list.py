"""``ocsm list`` subapp — read-only views over the v2 project/session tables."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import typer

from ocsm import queries
from ocsm.common import console, open_db, quote_path, refuse_subdirectory
from ocsm.format import format_projects_list, format_sessions_list, format_sessions_tree
from ocsm.projectid import resolve_project

app = typer.Typer(name="list", help="Show projects and sessions stored in the database", no_args_is_help=True)


@app.command("project")
def list_projects_cmd(ctx: typer.Context):
    """List all unique projects."""
    conn = open_db(ctx)
    try:
        rows = queries.list_projects(conn)
    finally:
        conn.close()
    if not rows:
        console.print("No projects found.")
        return
    console.print(format_projects_list(rows))


def _project_filter_id(conn: sqlite3.Connection, value: str) -> str:
    """``--project`` value to a project id: a known id is used verbatim (exact
    match on the ``project`` id column); a directory that no longer exists is
    looked up in the registered ``project``/``worktree`` rows; anything else is
    treated as a project directory and resolved purely via
    :func:`ocsm.projectid.resolve_project` (the registry is never written).
    A subdirectory of a git/hg checkout is refused: it would list the whole
    project, where ``--directory`` lists that one folder."""
    known = queries.project_id_for_reference(conn, value)
    if known is not None:
        return known
    path = Path(value).expanduser()
    if not path.exists():
        console.print(f"[red]Error:[/red] project path not found: {value}")
        raise typer.Exit(1)
    try:
        resolved = resolve_project(path)
    except OSError as e:
        console.print(f"[red]Error:[/red] cannot resolve project path '{value}': {e}")
        raise typer.Exit(1)
    refuse_subdirectory("--project", path, resolved, [
        f"To list the whole project:  ocsm list session --project {quote_path(resolved.directory)}",
        f"To list only this folder:   ocsm list session --directory {quote_path(path)}",
    ])
    return resolved.id


@app.command("session")
def list_sessions_cmd(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help="Filter by project folder or project id"),
    directory: str = typer.Option(
        None, "--directory", "-d", help="Filter by the folder the sessions were recorded in (this folder only)"
    ),
    flat: bool = typer.Option(False, "--flat", help="Include subagent sessions"),
    tree: bool = typer.Option(False, "--tree", help="Show sessions in tree structure"),
):
    """List sessions: all of them, those of a project, or those recorded in one folder.

    ``--directory`` is what OpenCode's session list shows when it is opened in
    that folder; ``--project`` spans every folder and worktree of the project.
    """
    if flat and tree:
        console.print("[red]Error:[/red] --flat and --tree are mutually exclusive.")
        raise typer.Exit(1)
    if project and directory:
        console.print("[red]Error:[/red] --project and --directory are mutually exclusive.")
        raise typer.Exit(1)
    conn = open_db(ctx)
    try:
        if directory:
            rows = queries.list_sessions(conn, directory=queries.storage_directory(Path(directory).expanduser()))
        else:
            rows = queries.list_sessions(conn, project_id=_project_filter_id(conn, project) if project else None)
    finally:
        conn.close()
    if not flat and not tree:
        rows = [row for row in rows if not row["parent_id"]]
    if not rows:
        msg = "No sessions found."
        if directory:
            msg = f"No sessions found for directory '{directory}'."
        elif project:
            msg = f"No sessions found for project '{project}'."
        console.print(msg)
        return
    console.print(format_sessions_tree(rows) if tree else format_sessions_list(rows))
