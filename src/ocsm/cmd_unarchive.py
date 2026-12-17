"""``ocsm unarchive`` — clear the archive flag so sessions show up again.

OpenCode's archive is one column: ``session_v2.time_archived`` holds a
timestamp while a session is archived and NULL while it is live, and the
session list only shows live rows. A *subagent* is a session carrying a
``parent_id`` — OpenCode never lists it on its own, it belongs to its root
session — so ``ocsm unarchive sessions`` restores the non-subagent (root)
rows by default and ``--include-subagents`` widens that.

Selection: ``--agent`` restricts the run to one or more agent names (the
``session_v2.agent`` column), ``--by-agent`` prints the archived sessions
grouped by agent and asks which groups to restore first, ``--list`` prints
what is archived (with the root/subagent kind) and exits. ``--dry-run``
writes nothing.

Like every ocsm write, the run is gated by the schema check, takes a WAL
checkpoint + timestamped backup before the first write, and verifies the
database afterwards. ``--with-project`` also clears the project's archive
flag: OpenCode can keep a restored session out of the sidebar while its
project row is still archived.
"""

from __future__ import annotations

import sqlite3

import typer
from rich.markup import escape
from rich.table import Table

from ocsm import queries
from ocsm.common import console, is_interactive, open_db, require_writable_schema
from ocsm.format import format_timestamp

app = typer.Typer(name="unarchive", help="Unarchive archived sessions", no_args_is_help=True)


def _kind(row: dict) -> str:
    """What OpenCode calls the row: a subagent has a parent session."""
    return "subagent" if row["parent_id"] else "root"


def _archived_rows(
    conn: sqlite3.Connection, *, agents: list[str] | None
) -> list[dict]:
    """Every archived session matching the agent filter, most recently archived first."""
    rows = queries.list_sessions(conn, archived=True)
    if agents:
        wanted = {agent.lower() for agent in agents}
        rows = [row for row in rows if (row["agent"] or "").lower() in wanted]
    return sorted(rows, key=lambda row: row["time_archived"] or 0, reverse=True)


def _print_rows(rows: list[dict]) -> None:
    table = Table(title="Archived sessions")
    table.add_column("session", overflow="fold")
    table.add_column("kind")
    table.add_column("agent")
    table.add_column("archived")
    table.add_column("title", overflow="fold")
    table.add_column("directory", overflow="fold")
    for row in rows:
        table.add_row(
            row["id"],
            _kind(row),
            row["agent"] or "-",
            format_timestamp(row["time_archived"]),
            escape(row["title"] or "(untitled)"),
            escape(row["directory"] or ""),
        )
    console.print(table)


def _agent_groups(rows: list[dict]) -> dict[str, list[dict]]:
    """``{agent: rows}``, sorted, with ``(none)`` for rows without an agent."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row["agent"] or "(none)", []).append(row)
    return dict(sorted(groups.items()))


def _choose_agents(groups: dict[str, list[dict]]) -> list[str] | None:
    """Ask which agent groups to unarchive; ``None`` when cancelled."""
    names = list(groups)
    console.print("\n[bold]Archived sessions by agent:[/bold]")
    for index, name in enumerate(names, 1):
        console.print(f"  [{index}] {escape(name)}  [dim]{len(groups[name])} session(s)[/dim]")
    try:
        answer = input("\nUnarchive which agents? (1,2 / 'a' = all / empty = cancel): ")
    except (EOFError, KeyboardInterrupt):
        return None
    text = answer.strip().lower()
    if not text:
        return None
    if text in ("a", "all"):
        return names
    chosen: list[str] = []
    for part in text.replace(",", " ").split():
        if not part.isdigit() or not 1 <= int(part) <= len(names):
            console.print(f"[red]Error:[/red] unknown selection '{escape(part)}'.")
            return None
        chosen.append(names[int(part) - 1])
    return list(dict.fromkeys(chosen))


@app.command("sessions")
def unarchive_sessions_cmd(
    ctx: typer.Context,
    agent: list[str] = typer.Option(
        None, "--agent", "-a", help="Only sessions of this agent (repeatable)"
    ),
    include_subagents: bool = typer.Option(
        False, "--include-subagents",
        help="Also unarchive subagent sessions (rows that have a parent session)",
    ),
    by_agent: bool = typer.Option(
        False, "--by-agent", help="Interactive: choose the agents to unarchive first"
    ),
    list_only: bool = typer.Option(False, "--list", "-l", help="Show the archived sessions and exit"),
    with_project: bool = typer.Option(
        False, "--with-project", help="Also clear the archive flag of their projects"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the plan without writing or backing up"
    ),
) -> None:
    """Unarchive sessions: root sessions by default, subagents with --include-subagents.

    A subagent is a session with a parent session; OpenCode never lists it on
    its own, so restoring only the root sessions is what brings conversations
    back into the sidebar. ``--agent`` / ``--by-agent`` narrow the selection,
    ``--list`` only shows it.
    """
    db_path = ctx.obj["db_path"]
    conn = open_db(ctx)
    try:
        rows = _archived_rows(conn, agents=agent)
        if not rows:
            console.print("No archived sessions matched.")
            return
        roots = sum(1 for row in rows if not row["parent_id"])
        subagents = len(rows) - roots
        if list_only:
            _print_rows(rows)
            console.print(
                f"[dim]{len(rows)} archived session(s): {roots} root, {subagents} subagent."
                " Unarchiving restores root sessions unless --include-subagents is given.[/dim]"
            )
            return
        rows = rows if include_subagents else [row for row in rows if not row["parent_id"]]
        if not rows:
            console.print(
                f"No archived root sessions matched ({subagents} subagent session(s);"
                " add --include-subagents to restore them)."
            )
            return
        _print_rows(rows)
        if by_agent:
            if not is_interactive():
                console.print("[red]Error:[/red] --by-agent needs a TTY to ask which agents to restore.")
                raise typer.Exit(1)
            chosen = _choose_agents(_agent_groups(rows))
            if chosen is None:
                console.print("[yellow]Nothing selected; no session was unarchived.[/yellow]")
                return
            keep = set(chosen)
            rows = [row for row in rows if (row["agent"] or "(none)") in keep]

        console.print(f"\n[bold]{len(rows)} session(s) to unarchive.[/bold]")
        if dry_run:
            console.print("[dim]--dry-run: no changes made, no backup created.[/dim]")
            return

        require_writable_schema(conn)
        backup = queries.checkpoint_and_backup(db_path)
        restored = queries.unarchive_sessions(conn, [row["id"] for row in rows])
        projects = 0
        if with_project:
            projects = queries.unarchive_projects(conn, sorted({row["project_id"] for row in rows}))
        problems = queries.verify_database(conn, [row["id"] for row in rows])
    finally:
        conn.close()

    console.print(f"[green]Unarchived {restored} session(s).[/green]")
    if with_project:
        console.print(f"[dim]  project archive flags cleared: {projects}[/dim]")
    console.print(f"[dim]  backup: {backup}[/dim]")
    console.print("[dim]  Reload OpenCode (or restart it) to see the sessions again.[/dim]")
    if problems:
        console.print("[red]Verification problems:[/red]")
        for problem in problems:
            console.print(f"  [red]{problem}[/red]")
        raise typer.Exit(1)
