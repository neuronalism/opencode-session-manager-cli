"""``ocsm export`` — write sessions out as markdown, readable JSON, or
import-safe raw JSON.

All three commands are read-only walks over the v2 tables that delegate every
rendering and placement decision to the shared :func:`ocsm.common.export_sessions`
walker. ``--tree``/``--flat`` widen the export to the full subagent subtree
(recursed locally over ``parent_id``); by default only the session itself —
resp. the scope's root sessions — is written, matching the v1 UX.

Three scopes, because OpenCode's session list shows a session only in the
folder it was recorded in (the TUI picker asks for ``project`` + ``subpath``):

- ``session``   — one session by id;
- ``directory`` — the sessions recorded in one folder, i.e. what OpenCode lists
  when it is opened there (the folders below it are not included);
- ``project``   — every session of a project, all of its folders and worktrees.

A subdirectory of a git/hg checkout belongs to the whole project, so
``project --from <subdirectory>`` is refused and both right commands are
named (:func:`ocsm.common.refuse_subdirectory`).
"""

from __future__ import annotations

from pathlib import Path

import typer

from ocsm.common import console, export_sessions, open_db, quote_path, refuse_subdirectory
from ocsm.projectid import resolve_project
from ocsm import queries

app = typer.Typer(
    name="export",
    help="Export sessions as markdown, JSON or raw JSON",
    no_args_is_help=True,
)

_FORMATS = ("markdown", "json", "raw")
_TOOL_CALL_LEVELS = ("none", "info", "details")


def _children_map(rows: list[dict]) -> dict[str | None, list[dict]]:
    """Group session rows by their ``parent_id``."""
    children: dict[str | None, list[dict]] = {}
    for row in rows:
        children.setdefault(row["parent_id"], []).append(row)
    return children


def _subtree(children: dict[str | None, list[dict]], root_id: str) -> list[dict]:
    """All descendants of ``root_id``, breadth-first (the root itself excluded)."""
    out: list[dict] = []
    frontier = [root_id]
    while frontier:
        next_frontier: list[str] = []
        for parent in frontier:
            for row in children.get(parent, []):
                out.append(row)
                next_frontier.append(row["id"])
        frontier = next_frontier
    return out


def _validate_options(fmt: str, tool_calls: str, *, tree: bool, flat: bool) -> None:
    if tree and flat:
        console.print("[red]Error:[/red] --flat and --tree are mutually exclusive.")
        raise typer.Exit(1)
    if fmt not in _FORMATS:
        console.print(
            f"[red]Error:[/red] Unknown format '{fmt}' (expected: {'/'.join(_FORMATS)})."
        )
        raise typer.Exit(1)
    if tool_calls not in _TOOL_CALL_LEVELS:
        console.print(
            f"[red]Error:[/red] Unknown tool call level '{tool_calls}'"
            f" (expected: {'/'.join(_TOOL_CALL_LEVELS)})."
        )
        raise typer.Exit(1)


def _report(exported: list[Path], *, dry_run: bool) -> None:
    verb = "Would export to" if dry_run else "Exported to"
    for path in exported:
        console.print(f"{verb} {path}")
    if dry_run:
        console.print("\n[dim]--dry-run: no files written.[/dim]")


def _groups(rows: list[dict], *, tree: bool, flat: bool) -> list[list[dict]]:
    """What to hand the export walker: one group per root session with ``--tree``
    (its subagent descendants follow), every row in a single group otherwise."""
    own_ids = {row["id"] for row in rows}

    def is_root(row: dict) -> bool:
        # A session whose parent is gone (or lives in another project)
        # roots its own subtree instead of being silently dropped.
        return not row["parent_id"] or row["parent_id"] not in own_ids

    if tree:
        children = _children_map(rows)
        return [[root, *_subtree(children, root["id"])] for root in rows if is_root(root)]
    selected = rows if flat else [row for row in rows if is_root(row)]
    return [selected] if selected else []


def _export(
    conn, rows: list[dict], *, to, to_project, fmt, tree, flat, thinking, tool_calls, dry_run
) -> list[Path]:
    exported: list[Path] = []
    for group in _groups(rows, tree=tree, flat=flat):
        exported.extend(
            export_sessions(
                conn, group, to=to, to_project=to_project, fmt=fmt, tree=tree,
                thinking=thinking, tool_calls=tool_calls, dry_run=dry_run,
            )
        )
    return exported


@app.command("session")
def export_session_cmd(
    ctx: typer.Context,
    session_id: str = typer.Option(..., "--from", help="Session ID to export"),
    to: Path | None = typer.Option(None, "--to", help="Output directory"),
    to_project: Path | None = typer.Option(None, "--to-project", help="Output to project's .opencode dir"),
    fmt: str = typer.Option("markdown", "--format", "-f", help="Export format: markdown, json or raw"),
    tree: bool = typer.Option(False, "--tree", help="Export session and all subagent sessions (tree layout)"),
    flat: bool = typer.Option(False, "--flat", help="Export session and all subagent sessions (flat layout)"),
    thinking: bool = typer.Option(True, "--thinking", help="Include reasoning parts"),
    tool_calls: str = typer.Option("info", "--tool-call", help="Tool call detail level: none, info, details"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be exported and exit without writing"),
):
    """Export a session as markdown, JSON or raw JSON."""
    _validate_options(fmt, tool_calls, tree=tree, flat=flat)
    conn = open_db(ctx)
    try:
        row = queries.session_row(conn, session_id)
        if row is None:
            console.print(f"[red]Error:[/red] Session '{session_id}' not found.")
            raise typer.Exit(1)
        rows = [row]
        if tree or flat:
            children = _children_map(queries.list_sessions(conn))
            rows += _subtree(children, session_id)
        exported = export_sessions(
            conn, rows, to=to, to_project=to_project, fmt=fmt, tree=tree,
            thinking=thinking, tool_calls=tool_calls, dry_run=dry_run,
        )
    finally:
        conn.close()
    _report(exported, dry_run=dry_run)


@app.command("project")
def export_project_cmd(
    ctx: typer.Context,
    project: str = typer.Option(..., "--from", help="Project directory or project ID"),
    to: Path | None = typer.Option(None, "--to", help="Output directory"),
    to_project: Path | None = typer.Option(None, "--to-project", help="Output to project's .opencode dir"),
    fmt: str = typer.Option("markdown", "--format", "-f", help="Export format: markdown, json or raw"),
    tree: bool = typer.Option(False, "--tree", help="Export with subagent sessions (tree layout)"),
    flat: bool = typer.Option(False, "--flat", help="Export with subagent sessions (flat layout)"),
    thinking: bool = typer.Option(True, "--thinking", help="Include reasoning parts"),
    tool_calls: str = typer.Option("info", "--tool-call", help="Tool call detail level: none, info, details"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be exported and exit without writing"),
):
    """Export all sessions of a project.

    ``--from`` accepts a project id (exact match against the ``project`` table)
    or a directory — one that still exists is resolved with OpenCode's identity
    algorithm, one that is gone through the registered ``project``/``worktree``
    rows. It must be the project folder: a subdirectory of the checkout is
    refused, with the ``export directory`` command for that folder.
    ``--tree`` gives every root session its own subdirectory holding its
    subagent descendants; by default only the project's root sessions are
    exported.
    """
    _validate_options(fmt, tool_calls, tree=tree, flat=flat)
    conn = open_db(ctx)
    try:
        project_id = queries.project_id_for_reference(conn, project)
        if project_id is None:
            path = Path(project).expanduser()
            resolved = resolve_project(path)
            refuse_subdirectory("--from", path, resolved, [
                f"To export the whole project:  ocsm export project --from {quote_path(resolved.directory)}",
                f"To export only this folder:   ocsm export directory --from {quote_path(path)}",
            ])
            project_id = resolved.id
        rows = queries.list_sessions(conn, project_id=project_id)
        if not _groups(rows, tree=tree, flat=flat):
            console.print(f"[red]Error:[/red] No sessions found for project '{project}'.")
            raise typer.Exit(1)
        exported = _export(
            conn, rows, to=to, to_project=to_project, fmt=fmt, tree=tree, flat=flat,
            thinking=thinking, tool_calls=tool_calls, dry_run=dry_run,
        )
    finally:
        conn.close()
    _report(exported, dry_run=dry_run)


@app.command("directory")
def export_directory_cmd(
    ctx: typer.Context,
    directory: str = typer.Option(
        ..., "--from", help="Folder the sessions were recorded in (this folder only, not the folders below it)"
    ),
    to: Path | None = typer.Option(None, "--to", help="Output directory"),
    to_project: Path | None = typer.Option(None, "--to-project", help="Output to project's .opencode dir"),
    fmt: str = typer.Option("markdown", "--format", "-f", help="Export format: markdown, json or raw"),
    tree: bool = typer.Option(False, "--tree", help="Export with subagent sessions (tree layout)"),
    flat: bool = typer.Option(False, "--flat", help="Export with subagent sessions (flat layout)"),
    thinking: bool = typer.Option(True, "--thinking", help="Include reasoning parts"),
    tool_calls: str = typer.Option("info", "--tool-call", help="Tool call detail level: none, info, details"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be exported and exit without writing"),
):
    """Export the sessions recorded in one folder.

    That is what OpenCode's session list shows when it is opened in that
    folder. Sessions recorded in the folders below it are not included —
    each of them is an ``export directory`` of its own. The folder need not
    exist anymore; the sessions still say where they were recorded.
    ``--tree``/``--flat`` add the subagents recorded here.
    """
    _validate_options(fmt, tool_calls, tree=tree, flat=flat)
    conn = open_db(ctx)
    try:
        rows = queries.list_sessions(conn, directory=queries.storage_directory(Path(directory).expanduser()))
        if not _groups(rows, tree=tree, flat=flat):
            console.print(f"[red]Error:[/red] No sessions found for directory '{directory}'.")
            raise typer.Exit(1)
        exported = _export(
            conn, rows, to=to, to_project=to_project, fmt=fmt, tree=tree, flat=flat,
            thinking=thinking, tool_calls=tool_calls, dry_run=dry_run,
        )
    finally:
        conn.close()
    _report(exported, dry_run=dry_run)
