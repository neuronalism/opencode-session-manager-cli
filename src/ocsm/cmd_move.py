"""``ocsm move`` — re-place sessions under a new project directory.

Semantics follow OpenCode 2.4.5 ``SessionEvent.Moved``
(``session/projector.ts:1025-1035``): a move rewrites only the ``session_v2``
placement columns (``project_id``/``directory``/``path``) and registers the
target's ``project``/``worktree`` rows. Message payloads keep the paths they
were recorded with, exactly like OpenCode's own move — v1 ocsm additionally
substituted old paths inside message data, which v2 intentionally drops.

Where a session lands: the TUI session picker lists ``project`` + ``subpath``
with exact equality on ``session_v2.path``, so the subdirectory a session
belongs to is part of OpenCode's model. Every session therefore keeps the
relative subdirectory it was recorded in — ``<to>/<path>`` — and only drops to
the target root when the target has no such directory (a folder that did not
come along): still reachable, never dangling on a path nobody can open.

A linked worktree is another checkout of the same project, not a subdirectory
of it: while its directory still resolves to the project, its sessions stay
exactly where they are. Only sessions of a worktree that no longer exists
fall back to the target like any other session.

Moving a folder onto itself changes nothing.

A folder OpenCode identifies by its path (no remote, commit or cached id) is a
new project at the new location; its sessions are re-filed under the new id
and the plan says so.

UX follows the v1 ``move project`` command: ``--from`` (old project directory
or its project id) and ``--to`` (new directory, which must exist on disk so
``Project.resolve`` sees the same identity OpenCode will), a plan preview,
then a pre-write backup, the move itself, and a post-move report. Like v1
there is no interactive confirmation gate — the backup is the safety net;
``--dry-run`` shows the plan without writing anything.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path, PurePosixPath

import typer
from rich.table import Table

from ocsm import queries
from ocsm.common import console, open_db, quote_path, refuse_subdirectory, require_writable_schema
from ocsm.projectid import ResolvedProject, path_identity, resolve_project
from ocsm.queries import OcsmError

app = typer.Typer(name="move", help="Re-place sessions under a new project directory", no_args_is_help=True)


def _old_project_id(conn: sqlite3.Connection, from_ref: str, to_dir: Path) -> str:
    """``--from`` accepts a project id (exact match against ``project.id``) or
    a directory. A directory that still exists is resolved purely like
    ``Project.resolve``; one that no longer exists is looked up in the
    registry (:func:`ocsm.queries.project_id_for_reference`) — a VCS
    project's id comes from its remote or root commit and cannot be
    recomputed from a path that is gone. A subdirectory of the checkout is
    refused: a move re-places the whole project."""
    known = queries.project_id_for_reference(conn, from_ref)
    if known is not None:
        return known
    path = Path(from_ref).expanduser()
    resolved = resolve_project(path)
    refuse_subdirectory("--from", path, resolved, [
        "A move re-places the whole project:",
        f"ocsm move project --from {quote_path(resolved.directory)} --to {quote_path(to_dir)}",
    ])
    return resolved.id


def _inside(directory: str | Path, root: str | None) -> bool:
    """Whether ``directory`` lies under ``root`` (either form of separator,
    either case) — ``root`` is the canonical checkout the sessions move out of."""
    if not root:
        return False
    base = queries.comparable_path(root)
    here = queries.comparable_path(directory)
    return here == base or here.startswith(base.rstrip("\\/") + os.sep)


def _kept_worktree(
    row: dict, to_resolved: ResolvedProject, old_canonical: str | None, resolve: queries.Resolver
) -> Path | None:
    """The linked worktree a session stays in, or ``None``.

    A session outside the canonical checkout the move leaves behind sits in
    another checkout — a linked worktree — of the project. While that
    directory still exists and still resolves to the very project the move
    targets, the session keeps it; a worktree that was removed, or no longer
    belongs to the project, cannot keep anything.
    """
    if not row["directory"]:
        return None
    directory = Path(row["directory"])
    if _inside(directory, old_canonical) or not directory.is_dir():
        return None
    try:
        same_project = resolve(directory).id == to_resolved.id
    except OSError:
        return None
    return directory if same_project else None


def _move_target(row: dict, to_dir: Path) -> Path:
    """Where a session that moves lands.

    ``<to>/<path>`` while the target has that subdirectory — the session stays
    visible exactly where it was, relative to the project. Otherwise the
    target root. Only a plain relative subpath is honoured: ``..``, an
    absolute or a root form (``"."`` / ``"/"``) names no subdirectory and
    must never steer a session outside ``to_dir``.
    """
    subpath = PurePosixPath(str(row["path"] or "").replace("\\", "/"))
    if subpath.parts and not subpath.is_absolute() and ".." not in subpath.parts:
        candidate = to_dir.joinpath(*subpath.parts)
        if candidate.is_dir():
            return candidate
    return to_dir


def _print_project_overview(conn: sqlite3.Connection) -> None:
    """n=0 troubleshooting aid: the projects the database actually knows."""
    projects = queries.list_projects(conn)
    if not projects:
        console.print("[dim]The project table is empty.[/dim]")
        return
    table = Table(title="Projects currently in the database")
    table.add_column("project id", overflow="fold")
    table.add_column("worktree", overflow="fold")
    table.add_column("sessions", justify="right")
    for project in projects:
        table.add_row(project["id"], project["worktree"] or "", str(project["session_count"]))
    console.print(table)


@app.command("project")
def move_project_cmd(
    ctx: typer.Context,
    from_ref: str = typer.Option(
        ..., "--from", help="Old project directory path (or its project id)"
    ),
    to_dir: Path = typer.Option(
        ..., "--to", help="New project directory path (must exist on disk)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the move plan and exit without writing anything"
    ),
) -> None:
    """Move all sessions of one project under a new project directory.

    Each session keeps the relative subdirectory it was recorded in
    (``<to>/<path>``); a session whose subdirectory does not exist at the
    target moves to the target root instead, so it stays visible. Sessions in
    a linked worktree that still belongs to the project stay there."""
    if not to_dir.is_dir():
        console.print(f"[red]Error:[/red] target directory does not exist: {to_dir}")
        raise typer.Exit(1)
    to_resolved = resolve_project(to_dir)
    refuse_subdirectory("--to", to_dir, to_resolved, [
        "A move re-places the project relative to its root:",
        f"ocsm move project --from {quote_path(from_ref)} --to {quote_path(to_resolved.directory)}",
    ])

    conn = open_db(ctx)
    try:
        old_project_id = _old_project_id(conn, from_ref, to_dir)
        rows = queries.list_sessions(conn, project_id=old_project_id)
        if not rows:
            console.print(
                f"[yellow]No sessions are attached to project '{old_project_id}'.[/yellow]"
            )
            _print_project_overview(conn)
            raise typer.Exit(1)

        resolve = queries.Resolver(resolve_project)
        # The canonical checkout the sessions move out of: as registered, or —
        # without a project row — the ``--from`` directory itself.
        old_canonical = queries.registered_canonical(conn, old_project_id)
        if old_canonical is None and Path(from_ref).expanduser().is_dir():
            old_canonical = resolve_project(Path(from_ref).expanduser()).canonical
        kept = {row["id"]: _kept_worktree(row, to_resolved, old_canonical, resolve) for row in rows}
        targets = {row["id"]: kept[row["id"]] or _move_target(row, to_dir) for row in rows}
        places = {}
        for row in rows:
            # A kept worktree session is placed the way its own worktree resolves: the
            # same project, but ``path`` is relative to that worktree's root.
            resolved = to_resolved if kept[row["id"]] is None else resolve(kept[row["id"]])
            places[row["id"]] = queries.placement(resolved, targets[row["id"]])
        moving = [
            row for row in rows
            if kept[row["id"]] is None and (
                (row["project_id"], row["directory"], row["path"])
                != (places[row["id"]]["project_id"], places[row["id"]]["directory"], places[row["id"]]["path"])
            )
        ]
        kept_worktrees = sorted({
            str(kept[row["id"]]).replace("\\", "/") for row in rows if kept[row["id"]] is not None
        })
        if not moving:
            console.print(
                "[yellow]Sessions are already at the target placement. Nothing to do.[/yellow]"
            )
            raise typer.Exit(0)
        keeps_subdir = sum(1 for row in moving if targets[row["id"]] != to_dir)
        loses_subdir = sum(1 for row in moving if row["path"] and targets[row["id"]] == to_dir)
        root = queries.placement(to_resolved, to_dir)["directory"]

        console.print(
            f"Moving {len(moving)} session(s) from project '{old_project_id}' to '{root}'"
        )
        table = Table(title="Sessions to move")
        table.add_column("session", overflow="fold")
        table.add_column("title", overflow="fold")
        table.add_column("old directory", overflow="fold")
        table.add_column("new directory", overflow="fold")
        table.add_column("new path", overflow="fold")
        for row in moving:
            place = places[row["id"]]
            table.add_row(row["id"], row["title"] or "", row["directory"], place["directory"], place["path"])
        console.print(table)
        console.print(f"Target project id: [bold]{to_resolved.id}[/bold]")
        if old_project_id != to_resolved.id:
            console.print(f"[yellow]Project id changes:[/yellow] {old_project_id} -> {to_resolved.id}")
            if to_resolved.id == path_identity(to_resolved.canonical):
                console.print(
                    "[dim]OpenCode identifies this folder by its path (no remote, commit or"
                    " cached id), so the moved folder is a new project there.[/dim]"
                )
        if any(row["path"] for row in moving):
            console.print(
                f"[dim]Subdirectories: {keeps_subdir} session(s) keep theirs,"
                f" {loses_subdir} move to the target root (that subdirectory does not exist there).[/dim]"
            )
        if kept_worktrees:
            console.print(
                "[dim]Not moved — still in a linked worktree of this project:[/dim] " + ", ".join(kept_worktrees)
            )

        if dry_run:
            console.print("\n[dim]--dry-run: no changes made, no backup created.[/dim]")
            return

        require_writable_schema(conn)
        backup_path = queries.checkpoint_and_backup(ctx.obj["db_path"])
        to_resolved = queries.resolve_and_register(conn, to_dir)

        moved = 0
        try:
            for row in moving:
                queries.move_session(
                    conn, row["id"], resolved=to_resolved, target_directory=targets[row["id"]]
                )
                moved += 1
        except (OcsmError, sqlite3.Error) as e:
            console.print(
                f"[red]Error:[/red] move failed after {moved}/{len(moving)} session(s): {e}"
            )
            console.print(f"[dim]Backup of the pre-move database: {backup_path}[/dim]")
            raise typer.Exit(1)

        problems = queries.verify_database(conn, [row["id"] for row in moving])
        if problems:
            for problem in problems:
                console.print(f"[red]Verification problem:[/red] {problem}")
            raise typer.Exit(1)

        console.print(f"[green]Moved {moved} session(s) to '{root}'[/green]")
        console.print(f"  new project_id: {to_resolved.id}")
        console.print(f"[dim]Backup: {backup_path}[/dim]")
        console.print(
            "[dim]Delete the backup manually once you confirm everything works.[/dim]"
        )
    finally:
        conn.close()
