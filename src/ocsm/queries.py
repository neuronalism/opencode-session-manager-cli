"""OpenCode v2 storage layer.

Reads and writes ONLY the v2 tables introduced by the OpenCode 2.x storage
rewrite (source of truth: the OpenCode 2.4.5 sources at
``D:\\Code\\opencode-src\\latest``, ``packages/core/src`` — ``session/sql.ts``,
``database/schema.gen.ts``, ``session/projector.ts``, ``session/transfer.ts``,
``session/blob.ts``, ``bus.ts``; ``file:line`` references below are 2.4.5 line
numbers). The legacy ``session``/``message``/``part``/``todo`` tables and the
deprecated ``project_directory`` table are never touched: OpenCode's own
runtime ignores them after the one-shot ``v1-migration`` completes, and ocsm
does not perform migrations.

Table map used here:

- ``session_v2``       — one row per session (37 columns, v2-only columns
                         ``fork_session_id``/``time_suspended``/``idle_outcome``/...).
- ``session_message``  — messages; ``data`` is the full message object minus
                         ``id``/``type`` (``SessionMessageData``).
- ``session_part``     — assistant part rows. OpenCode 2.4.4+ writes them by
                         default (``experimental.part_rows``, on unless a config
                         sets it to false) instead of inlining parts in
                         ``data.content``. Reads prefer them over the inline
                         content (``session/history.ts`` ``withParts``), so
                         exports merge them back into ``data.content``.
- ``event_sequence``   — per-aggregate durable-event watermark. A session row
                         without its ``event_sequence`` row breaks the next
                         message append (seq collision), so every insert
                         maintains it.
- ``project``/``worktree`` — project registry; ids must match
                         ``Project.resolve`` exactly (see :mod:`ocsm.projectid`).
- ``blob``/``blob_ref`` — deduplicated media store (``experimental.media_blob``,
                         off by default). Exported when messages carry
                         ``media:<sha256>`` references — a user ``files[]``
                         attachment's ``uri``, or a settled tool part's file
                         item; never a ``media:`` string quoted in text.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

from ocsm.projectid import ResolvedProject, relative_subpath, resolve_project, to_storage_path

SESSION_V2_COLUMNS = [
    "id", "project_id", "workspace_id", "parent_id", "fork_session_id", "fork_boundary",
    "slug", "directory", "path", "title", "version", "share_url",
    "summary_additions", "summary_deletions", "summary_files", "summary_diffs",
    "metadata", "cost", "tokens_input", "tokens_output", "tokens_reasoning",
    "tokens_cache_read", "tokens_cache_write", "revert", "permission", "agent", "model",
    "time_created", "time_updated", "time_compacting", "time_archived", "time_suspended",
    "resume_attempts", "time_idle", "time_viewed", "idle_outcome", "time_busy",
]
SESSION_MESSAGE_COLUMNS = ["id", "session_id", "type", "seq", "time_created", "time_updated", "data"]
SESSION_PART_COLUMNS = ["message_id", "session_id", "ordinal", "type", "call_id", "time_created", "time_updated", "data"]

#: ``Prompt.MediaRef``: ``media:`` plus the lowercase hex SHA-256 of a stored
#: blob's bytes. Matched against a ``uri`` field value only — a ``media:``
#: string quoted in message text is text, not a reference.
_MEDIA_URI = re.compile(r"^media:([0-9a-f]{64})$")


class OcsmError(Exception):
    """Base error for ocsm storage operations."""


class SessionExistsError(OcsmError):
    def __init__(self, session_id: str):
        super().__init__(f"session already exists: {session_id}")
        self.session_id = session_id


class SessionNotFoundError(OcsmError):
    def __init__(self, session_id: str):
        super().__init__(f"session not found: {session_id}")
        self.session_id = session_id


class ParentNotFoundError(OcsmError):
    def __init__(self, parent_id: str):
        super().__init__(f"parent session not found: {parent_id}")
        self.parent_id = parent_id


def now_ms() -> int:
    return int(time.time() * 1000)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


#: The OpenCode release whose v2 layout the column lists above were taken from.
SCHEMA_BASELINE = "OpenCode 2.4.5"


def check_v2_schema(conn: sqlite3.Connection, *, strict: bool = False) -> list[str]:
    """Refuse to operate on a database whose v2 schema is not what we expect.

    A *missing* column is fatal either way. A column ocsm does not know — a
    newer OpenCode added it — is only reported for readers (``strict=False``):
    ``list`` / ``export`` / ``verify`` are the rescue channel and must keep
    working, and ocsm's SQL names its columns so they run fine. Writers pass
    ``strict=True``: a raw export → delete → import round trip would silently
    reset the unknown columns to their defaults.

    Returns the notes to show the user (empty when the schema matches).
    """
    notes: list[str] = []
    for table, expected in (("session_v2", SESSION_V2_COLUMNS), ("session_message", SESSION_MESSAGE_COLUMNS)):
        actual = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if not actual:
            raise OcsmError(f"table is missing: {table} (database not migrated to the OpenCode v2 schema?)")
        missing = set(expected) - set(actual)
        if missing:
            raise OcsmError(f"table {table} is missing columns: {sorted(missing)}")
        unknown = set(actual) - set(expected)
        if unknown:
            note = f"table {table} has columns ocsm does not know ({SCHEMA_BASELINE} layout): {sorted(unknown)}"
            if strict:
                raise OcsmError(
                    f"database schema is newer than the {SCHEMA_BASELINE} layout ocsm was built against"
                    f" — {note}; refusing to write, update ocsm"
                )
            notes.append(note)
    return notes


# ---------------------------------------------------------------------------
# reads


def session_row(conn: sqlite3.Connection, session_id: str) -> dict | None:
    cols = ", ".join(SESSION_V2_COLUMNS)
    row = conn.execute(f"SELECT {cols} FROM session_v2 WHERE id = ?", (session_id,)).fetchone()
    return dict(zip(SESSION_V2_COLUMNS, row)) if row else None


def require_session(conn: sqlite3.Connection, session_id: str) -> dict:
    row = session_row(conn, session_id)
    if row is None:
        raise SessionNotFoundError(session_id)
    return row


def list_sessions(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
    directory: str | None = None,
    archived: bool | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Session rows in OpenCode's list order: ``time_updated DESC, id DESC``
    (``session/store.ts`` list ordering).

    ``directory`` is the exact folder sessions were recorded in — what
    OpenCode's session list shows when opened there — not the folders below
    it; it is :func:`storage_directory` form, compared without regard to case
    because a typed path may spell a folder differently than it is stored.

    ``archived`` selects one archive state: ``False`` only live sessions,
    ``True`` only archived ones, ``None`` (default) both. OpenCode's list
    shows only ``time_archived IS NULL`` rows.
    """
    cols = ", ".join(SESSION_V2_COLUMNS)
    conditions, params = [], []
    if project_id is not None:
        conditions.append("project_id = ?")
        params.append(project_id)
    if directory is not None:
        conditions.append("directory = ? COLLATE NOCASE")
        params.append(directory)
    if archived is not None:
        conditions.append("time_archived IS NOT NULL" if archived else "time_archived IS NULL")
    sql = f"SELECT {cols} FROM session_v2"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY time_updated DESC, id DESC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return [dict(zip(SESSION_V2_COLUMNS, row)) for row in conn.execute(sql, params).fetchall()]


def list_projects(conn: sqlite3.Connection) -> list[dict]:
    """Project rows with live session counts, most recently active first."""
    sql = """
        SELECT p.id, p.worktree, p.vcs, p.name, p.time_active, p.time_archived,
               (SELECT COUNT(*) FROM session_v2 s WHERE s.project_id = p.id) AS session_count,
               (SELECT MAX(s.time_updated) FROM session_v2 s WHERE s.project_id = p.id) AS latest_updated
        FROM project p
        ORDER BY latest_updated DESC, p.id
    """
    return [dict(row) for row in conn.execute(sql).fetchall()]


def session_messages(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    """Messages ordered by ``seq`` with ``data`` parsed.

    Assistant messages that already have ``session_part`` rows get their
    inline ``data.content`` replaced by those rows (ordinal order) — the
    ``SessionHistory.withParts`` read path — so exports carry whatever
    OpenCode itself would read back.
    """
    messages = [
        {
            "id": row["id"],
            "session_id": row["session_id"],
            "type": row["type"],
            "seq": row["seq"],
            "time_created": row["time_created"],
            "time_updated": row["time_updated"],
            "data": json.loads(row["data"]),
        }
        for row in conn.execute(
            f"SELECT {', '.join(SESSION_MESSAGE_COLUMNS)} FROM session_message"
            " WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
    ]
    assistant_ids = [m["id"] for m in messages if m["type"] == "assistant"]
    if not assistant_ids:
        return messages
    placeholders = ",".join("?" * len(assistant_ids))
    parts: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(
        f"SELECT {', '.join(SESSION_PART_COLUMNS)} FROM session_part"
        f" WHERE message_id IN ({placeholders}) ORDER BY message_id, ordinal",
        assistant_ids,
    ).fetchall():
        parts.setdefault(row["message_id"], []).append(row)
    for message in messages:
        rows = parts.get(message["id"])
        if rows:
            message["data"]["content"] = [json.loads(r["data"]) for r in rows]
    return messages


def latest_todos(messages: list[dict]) -> list[dict]:
    """Latest todo list derived from the most recent ``todowrite`` tool part
    (``tool/plugin/todo.ts`` stores the snapshot in ``state.metadata.todos``;
    v2 has no todo table)."""
    for message in reversed(messages):
        if message["type"] != "assistant":
            continue
        for part in reversed(message["data"].get("content") or []):
            if part.get("type") != "tool" or part.get("name") not in ("todowrite", "todo_write"):
                continue
            todos = ((part.get("state") or {}).get("metadata") or {}).get("todos")
            if isinstance(todos, list):
                return todos
    return []


def _ref_hash(item) -> str | None:
    """Blob hash of a file attachment or tool file item whose ``uri`` is a
    ``media:`` ref (``SessionStored.FileRef`` / ``ToolFileRef``)."""
    uri = item.get("uri") if isinstance(item, dict) else None
    match = _MEDIA_URI.match(uri) if isinstance(uri, str) else None
    return match.group(1) if match else None


def _collect_media_refs(data: dict, refs: set[str]) -> None:
    """``SessionBlob.collect`` (session/blob.ts:36-45): refs live in a user
    message's ``files``, or in the ``state.content`` of a settled tool part
    (``completed`` / ``error``) — the two shapes OpenCode itself hydrates."""
    files = data.get("files")
    if isinstance(files, list):
        for file in files:
            found = _ref_hash(file)
            if found:
                refs.add(found)
    parts = data.get("content")
    if isinstance(parts, list):
        for part in parts:
            state = part.get("state") if isinstance(part, dict) and part.get("type") == "tool" else None
            if not isinstance(state, dict) or state.get("status") not in ("completed", "error"):
                continue
            for item in state.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "file":
                    found = _ref_hash(item)
                    if found:
                        refs.add(found)


def message_media_refs(messages: list[dict]) -> set[str]:
    """Blob hashes referenced by the message payloads (structural refs only —
    the same rows OpenCode records in ``blob_ref``, never free-text matches)."""
    refs: set[str] = set()
    for message in messages:
        _collect_media_refs(message["data"], refs)
    return refs


def export_blobs(conn: sqlite3.Connection, hashes: list[str]) -> list[dict]:
    """Blob rows (data base64-encoded) for export payloads."""
    if not hashes:
        return []
    placeholders = ",".join("?" * len(hashes))
    rows = conn.execute(
        f"SELECT hash, mime, bytes, width, height, data, time_created FROM blob"
        f" WHERE hash IN ({placeholders}) ORDER BY hash",
        hashes,
    ).fetchall()
    missing = set(hashes) - {r["hash"] for r in rows}
    if missing:
        raise OcsmError(f"referenced blobs missing from the blob table: {sorted(missing)}")
    return [
        {
            "hash": r["hash"], "mime": r["mime"], "bytes": r["bytes"],
            "width": r["width"], "height": r["height"],
            "data": base64.b64encode(r["data"]).decode("ascii"),
            "time_created": r["time_created"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# project registry writes (Project.persist, project.ts:148-261)


def upsert_project(conn: sqlite3.Connection, resolved: ResolvedProject, *, now: int | None = None) -> None:
    """``upsertProject`` (project/sql.ts:49-63): insert the identity row, on
    conflict only reconcile ``vcs``."""
    now = now if now is not None else now_ms()
    worktree = to_storage_path(resolved.canonical)
    conn.execute(
        "INSERT INTO project (id, worktree, vcs, time_created, time_updated, time_active, sandboxes)"
        " VALUES (?, ?, ?, ?, ?, ?, '[]')"
        " ON CONFLICT(id) DO UPDATE SET"
        "  vcs = CASE WHEN ? IS NULL THEN NULL ELSE excluded.vcs END"
        " WHERE (? IS NULL AND project.vcs IS NOT NULL)"
        "    OR (? IS NOT NULL AND (project.vcs IS NULL OR project.vcs != excluded.vcs))",
        (resolved.id, worktree, resolved.vcs_type, now, now, now, resolved.vcs_type, resolved.vcs_type, resolved.vcs_type),
    )


def register_worktree_rows(conn: sqlite3.Connection, resolved: ResolvedProject, *, now: int | None = None) -> None:
    """``Project.persist`` tail (project.ts:188-260): only VCS projects get
    ``worktree`` rows — ``if (!project.vcs) return project`` — the canonical
    checkout, plus the linked worktree with strategy ``git`` when resolving
    from a non-main checkout. OpenCode never registers a plain directory, and
    reads the table back through ``worktree.list``."""
    if resolved.vcs_type is None:
        return
    now = now if now is not None else now_ms()
    conn.execute(
        "INSERT OR IGNORE INTO worktree (project_id, directory, strategy, time_created) VALUES (?, ?, NULL, ?)",
        (resolved.id, to_storage_path(resolved.canonical), now),
    )
    if not _same_storage(resolved.canonical, resolved.directory):
        conn.execute(
            "INSERT OR IGNORE INTO worktree (project_id, directory, strategy, time_created) VALUES (?, ?, ?, ?)",
            (resolved.id, to_storage_path(resolved.directory), "git" if resolved.vcs_type == "git" else None, now),
        )


def _same_storage(a: str, b: str) -> bool:
    return to_storage_path(a).lower() == to_storage_path(b).lower()


def _ensure_fk_pragma(conn: sqlite3.Connection) -> None:
    """Writes rely on ON DELETE CASCADE and FK enforcement, which SQLite only
    applies per-connection; make that explicit instead of trusting the caller."""
    conn.execute("PRAGMA foreign_keys = ON")


def _reconcile_project(conn: sqlite3.Connection, resolved: ResolvedProject) -> None:
    """The rest of ``Project.persist`` after the upsert (project.ts:173-186):
    a project that is resolved again is active again, and "clones share a
    project ID; only replace a canonical directory that is gone" — a folder
    that was really moved hands its canonical entry to the new location."""
    conn.execute(
        "UPDATE project SET time_archived = NULL WHERE id = ? AND time_archived IS NOT NULL", (resolved.id,)
    )
    previous = conn.execute("SELECT worktree FROM project WHERE id = ?", (resolved.id,)).fetchone()
    if previous and previous[0] and not _same_storage(previous[0], resolved.canonical) and not os.path.exists(previous[0]):
        conn.execute(
            "UPDATE project SET worktree = ? WHERE id = ?", (to_storage_path(resolved.canonical), resolved.id)
        )


def resolve_and_register(conn: sqlite3.Connection, directory: str | Path) -> ResolvedProject:
    """``Project.resolve`` + ``persist``: derive the identity for ``directory``
    and make sure the ``project``/``worktree`` rows exist."""
    resolved = resolve_project(directory)
    _ensure_fk_pragma(conn)
    with conn:
        upsert_project(conn, resolved)
        _reconcile_project(conn, resolved)
        register_worktree_rows(conn, resolved)
    return resolved


def storage_directory(directory: str | Path) -> str:
    """A folder the way the ``directory`` column stores it: real path with
    forward slashes. The folder need not exist — ``realpath`` then only
    normalizes — so the sessions of a deleted folder can still be found."""
    return to_storage_path(os.path.realpath(os.path.abspath(os.fspath(directory))))


def comparable_path(path: str | Path) -> str:
    """One string per folder: absolute, separators unified and case folded, so
    ``D:\\x\\y``, ``D:/x/y/`` and ``d:/x/y`` compare equal on Windows."""
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))


def project_id_for_reference(conn: sqlite3.Connection, ref: str) -> str | None:
    """A project reference — an id, or a directory that no longer exists — to its id.

    An id matches ``project.id``. A directory matches what the ``project`` and
    ``worktree`` tables registered, compared as text: a plain folder keeps its
    path-hash id after it disappears, but a VCS project's id comes from its
    remote or root commit and cannot be recomputed once the folder is gone;
    the registered rows are the only record then.

    A directory that still exists is deliberately not looked up: the caller
    resolves it the way OpenCode does right now. ``None`` when the database
    knows neither.
    """
    if not ref:
        return None
    if conn.execute("SELECT 1 FROM project WHERE id = ?", (ref,)).fetchone():
        return ref
    if os.path.isdir(os.path.expanduser(ref)):
        return None
    wanted = comparable_path(os.path.expanduser(ref))
    rows = conn.execute("SELECT id, worktree FROM project WHERE worktree IS NOT NULL").fetchall()
    rows += conn.execute("SELECT DISTINCT project_id, directory FROM worktree").fetchall()
    for project_id, directory in rows:
        if comparable_path(directory) == wanted:
            return project_id
    return None


def registered_canonical(conn: sqlite3.Connection, project_id: str) -> str | None:
    """``project.worktree`` — the canonical checkout as it was registered (it
    may name a folder that has moved since), or ``None`` without a project row."""
    row = conn.execute("SELECT worktree FROM project WHERE id = ?", (project_id,)).fetchone()
    return row[0] if row and row[0] else None


def placement(resolved: ResolvedProject, directory: str | Path) -> dict:
    """``directory``/``path``/``project_id`` columns for a session placed at
    ``directory`` (session.ts:318-329)."""
    real = os.path.realpath(os.path.abspath(str(directory)))
    return {
        "project_id": resolved.id,
        "directory": to_storage_path(real),
        "path": relative_subpath(resolved.directory, real),
    }


class Resolver:
    """``Project.resolve`` once per directory.

    Resolving shells out to git, and a project can keep thousands of sessions
    in one folder: resolving it per session kept a dry-run busy for minutes on
    a real database.
    """

    def __init__(self, resolve=resolve_project) -> None:
        self._resolve = resolve
        self._cache: dict[str, ResolvedProject] = {}

    def __call__(self, directory: str | Path) -> ResolvedProject:
        key = comparable_path(directory)
        if key not in self._cache:
            self._cache[key] = self._resolve(directory)
        return self._cache[key]


def recorded_home(recorded: str | None, resolved: ResolvedProject, resolve: Resolver | None = None) -> Path | None:
    """The folder a session returns to when its project is imported again, or ``None``.

    A session recorded in a folder that still exists and still belongs to the
    project being imported into goes back to that folder: OpenCode's session
    list shows a session only in the directory it was recorded in (the TUI
    picker asks for ``project`` + ``subpath``), so one placed at the project
    root would move in the UI. Anything else — a folder that is gone, or a
    session of another project — has no home here and lands in the target
    directory.
    """
    if not recorded or not os.path.isdir(recorded):
        return None
    try:
        home = (resolve or Resolver())(recorded)
    except OSError:
        return None
    return Path(recorded) if home.id == resolved.id else None


def import_destination(
    resolved: ResolvedProject,
    target: str | Path,
    recorded: str | None,
    resolve: Resolver | None = None,
) -> tuple[ResolvedProject, Path]:
    """``(resolved, directory)`` to insert a session with.

    ``import project`` and the ``sync`` pull bring a project's sessions back, so
    a session whose recorded folder is still part of the project returns there,
    resolved the way that folder resolves (the same project, but ``path`` is
    relative to that folder's worktree root). Otherwise the target directory.
    ``import session`` does not use this: it means "exactly this directory".
    """
    home = recorded_home(recorded, resolved, resolve)
    if home is None:
        return resolved, Path(target)
    return (resolve or Resolver())(home), home


# ---------------------------------------------------------------------------
# writes: import / move / delete


def insert_session_tree(
    conn: sqlite3.Connection,
    payload: dict,
    *,
    resolved: ResolvedProject,
    target_directory: str | Path,
) -> dict:
    """Insert one exported session tree (``session`` + ``messages`` + optional
    ``blobs``) at ``target_directory``, following ``session/transfer.ts``
    import semantics:

    - the session id is preserved as-is; an existing id is a hard conflict;
    - ``project_id``/``directory``/``path`` are recomputed for the destination;
    - message ids and seqs are preserved;
    - an ``event_sequence`` watermark row is created (``max`` message seq, or
      0 for an empty session) so the next append cannot collide — the
      v1 ocsm gap that made imported sessions un-writable, not just invisible.
    """
    check_v2_schema(conn, strict=True)
    session = dict(payload.get("session") or {})
    unknown = set(session) - set(SESSION_V2_COLUMNS)
    if unknown:
        raise OcsmError(f"payload session has unknown columns: {sorted(unknown)}")
    messages = list(payload.get("messages") or [])
    blobs = list(payload.get("blobs") or [])
    session_id = session.get("id")
    if not session_id:
        raise OcsmError("payload session is missing id")
    if session_row(conn, session_id) is not None:
        raise SessionExistsError(session_id)
    parent_id = session.get("parent_id")
    if parent_id and session_row(conn, parent_id) is None:
        raise ParentNotFoundError(parent_id)

    place = placement(resolved, target_directory)
    session.update(place)

    seen_seqs: set[int] = set()
    prepared_messages = []
    refs_by_message: dict[str, set[str]] = {}
    for message in messages:
        for column in ("id", "session_id", "type", "seq", "data"):
            if column not in message:
                raise OcsmError(f"payload message is missing {column}")
        seq = message["seq"]
        if seq in seen_seqs:
            raise OcsmError(f"duplicate message seq {seq} in payload")
        seen_seqs.add(seq)
        refs_by_message[message["id"]] = message_media_refs([message])
        prepared_messages.append({
            "id": message["id"],
            "session_id": session_id,
            "type": message["type"],
            "seq": seq,
            "time_created": message.get("time_created") or session["time_created"],
            "time_updated": message.get("time_updated") or session["time_updated"],
            "data": json.dumps(message["data"], ensure_ascii=False, separators=(",", ":")),
        })

    blob_rows = {b["hash"]: b for b in blobs}
    missing = set().union(*refs_by_message.values()) - set(blob_rows)
    if missing:
        # References with no exported blob would dangle in the destination.
        raise OcsmError(f"payload references blobs that were not exported: {sorted(missing)}")

    _ensure_fk_pragma(conn)
    with conn:
        upsert_project(conn, resolved)
        register_worktree_rows(conn, resolved)
        conn.execute(
            f"INSERT INTO session_v2 ({', '.join(session)}) VALUES ({', '.join('?' * len(session))})",
            [session[c] for c in session],
        )
        conn.executemany(
            f"INSERT INTO session_message ({', '.join(SESSION_MESSAGE_COLUMNS)})"
            f" VALUES ({', '.join('?' * len(SESSION_MESSAGE_COLUMNS))})",
            [tuple(m[c] for c in SESSION_MESSAGE_COLUMNS) for m in prepared_messages],
        )
        for blob in blobs:
            conn.execute(
                "INSERT OR IGNORE INTO blob (hash, mime, bytes, width, height, data, time_created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    blob["hash"], blob["mime"], blob["bytes"], blob.get("width"), blob.get("height"),
                    base64.b64decode(blob["data"]), blob.get("time_created") or now_ms(),
                ),
            )
        for message in prepared_messages:
            # SessionBlob.recordHashes (session/blob.ts:416-449): one blob_ref
            # row per blob the stored row names, at the owning message's seq.
            for ref in sorted(refs_by_message[message["id"]]):
                conn.execute(
                    "INSERT OR IGNORE INTO blob_ref (session_id, message_id, hash, seq) VALUES (?, ?, ?, ?)",
                    (session_id, message["id"], ref, message["seq"]),
                )
        watermark = max(seen_seqs) if seen_seqs else 0
        conn.execute(
            "INSERT INTO event_sequence (aggregate_id, seq, owner_id) VALUES (?, ?, NULL)"
            " ON CONFLICT(aggregate_id) DO UPDATE SET seq = max(event_sequence.seq, excluded.seq)",
            (session_id, watermark),
        )
    return session_row(conn, session_id) or session


def move_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    resolved: ResolvedProject,
    target_directory: str | Path,
) -> dict:
    """``SessionEvent.Moved`` projection (projector.ts:1025-1035): only the
    session placement columns change; message content keeps its recorded
    paths, exactly like OpenCode's own move."""
    check_v2_schema(conn, strict=True)
    require_session(conn, session_id)
    place = placement(resolved, target_directory)
    _ensure_fk_pragma(conn)
    with conn:
        upsert_project(conn, resolved)
        register_worktree_rows(conn, resolved)
        conn.execute(
            "UPDATE session_v2 SET project_id = ?, directory = ?, path = ? WHERE id = ?",
            (place["project_id"], place["directory"], place["path"], session_id),
        )
    return require_session(conn, session_id)


def unarchive_sessions(conn: sqlite3.Connection, session_ids: list[str]) -> int:
    """Clear ``session_v2.time_archived`` for ``session_ids``; returns rows changed.

    OpenCode's archive is the single ``time_archived`` column: a timestamp
    while the session is archived, NULL while it is live, and the session list
    shows only the live rows. Unarchiving therefore writes nothing else —
    placement, messages, blob refs and the project registration stay exactly
    as they are. One transaction; the caller takes the backup beforehand
    (the shared write pipeline), so a failed run never needs a rollback.
    """
    check_v2_schema(conn, strict=True)
    ids = list(dict.fromkeys(session_ids))
    if not ids:
        return 0
    _ensure_fk_pragma(conn)
    placeholders = ",".join("?" * len(ids))
    with conn:
        cur = conn.execute(
            f"UPDATE session_v2 SET time_archived = NULL WHERE id IN ({placeholders})", ids
        )
    return cur.rowcount


def unarchive_projects(conn: sqlite3.Connection, project_ids: list[str]) -> int:
    """Clear ``project.time_archived`` for ``project_ids``; returns rows changed.

    ``Project.persist`` unarchives a project when it is resolved again
    (project.ts:173-186), but a read-only rescue — the project folder is gone,
    or OpenCode is not started from it — needs the plain update. A restored
    session stays out of the sidebar while its project row is still archived.
    """
    check_v2_schema(conn, strict=True)
    ids = list(dict.fromkeys(project_ids))
    if not ids:
        return 0
    _ensure_fk_pragma(conn)
    placeholders = ",".join("?" * len(ids))
    with conn:
        cur = conn.execute(
            f"UPDATE project SET time_archived = NULL"
            f" WHERE time_archived IS NOT NULL AND id IN ({placeholders})",
            ids,
        )
    return cur.rowcount


def descendant_ids(conn: sqlite3.Connection, session_id: str) -> list[str]:
    """The session plus its recursive ``parent_id`` children (roots first)."""
    ids: list[str] = []
    frontier = [session_id]
    while frontier:
        placeholders = ",".join("?" * len(frontier))
        rows = conn.execute(
            f"SELECT id FROM session_v2 WHERE parent_id IN ({placeholders})", frontier
        ).fetchall()
        frontier = [r[0] for r in rows]
        ids.extend(frontier)
    return [session_id, *ids]


#: Backwards-compatible alias for the pre-release private name.
_descendant_ids = descendant_ids


def delete_session_tree_full(conn: sqlite3.Connection, session_id: str, *, recursive: bool = True) -> dict:
    """Full v2 delete, mirroring ``Session.remove`` + ``Bus.remove``:

    1. ``job`` rows for the session (jobs.cancelSession, job.ts:629);
    2. ``blob_ref`` rows plus blobs left unreferenced (SessionBlob.releaseSession);
    3. ``event`` + ``event_sequence`` rows (bus.remove);
    4. the ``session_v2`` row itself — child tables go via ON DELETE CASCADE.

    The legacy v1 tables (``session``/``message``/``part``/``todo``) are NOT
    touched; OpenCode's own delete leaves them too.
    """
    check_v2_schema(conn, strict=True)
    require_session(conn, session_id)
    ids = _descendant_ids(conn, session_id) if recursive else [session_id]
    counts = {"sessions": 0, "messages": 0, "parts": 0, "inbox": 0, "events": 0, "jobs": 0}
    _ensure_fk_pragma(conn)
    with conn:
        for sid in ids:
            counts["sessions"] += 1
            counts["messages"] += conn.execute(
                "SELECT COUNT(*) FROM session_message WHERE session_id = ?", (sid,)
            ).fetchone()[0]
            if _table_exists(conn, "session_part"):
                counts["parts"] += conn.execute(
                    "SELECT COUNT(*) FROM session_part WHERE session_id = ?", (sid,)
                ).fetchone()[0]
            if _table_exists(conn, "session_inbox"):
                counts["inbox"] += conn.execute(
                    "SELECT COUNT(*) FROM session_inbox WHERE session_id = ?", (sid,)
                ).fetchone()[0]
            if _table_exists(conn, "blob_ref"):
                conn.execute("DELETE FROM blob_ref WHERE session_id = ?", (sid,))
            if _table_exists(conn, "blob"):
                conn.execute("DELETE FROM blob WHERE hash NOT IN (SELECT hash FROM blob_ref)")
            if _table_exists(conn, "job"):
                cur = conn.execute(
                    "DELETE FROM job WHERE session_id = ? OR child_session_id = ?", (sid, sid)
                )
                counts["jobs"] += cur.rowcount or 0
            counts["events"] += conn.execute(
                "DELETE FROM event WHERE aggregate_id = ?", (sid,)
            ).rowcount or 0
            conn.execute("DELETE FROM event_sequence WHERE aggregate_id = ?", (sid,))
        placeholders = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM session_v2 WHERE id IN ({placeholders})", ids)
    return counts


# ---------------------------------------------------------------------------
# verification & housekeeping


def verify_database(conn: sqlite3.Connection, session_ids: list[str] | None = None) -> list[str]:
    """Post-write sanity checks. Returns a list of problems (empty = healthy)."""
    problems: list[str] = []
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        problems.append(f"integrity_check: {integrity}")
    for row in conn.execute("PRAGMA foreign_key_check").fetchall():
        problems.append(f"foreign_key_check: table {row[0]} rowid {row[1]} -> {row[2]}({row[3]})")
    orphans = conn.execute(
        "SELECT COUNT(*) FROM session_message m LEFT JOIN session_v2 s ON s.id = m.session_id"
        " WHERE s.id IS NULL"
    ).fetchone()[0]
    if orphans:
        problems.append(f"{orphans} session_message rows without a session_v2 parent")
    if _table_exists(conn, "session_part"):
        orphans = conn.execute(
            "SELECT COUNT(*) FROM session_part p LEFT JOIN session_message m ON m.id = p.message_id"
            " WHERE m.id IS NULL"
        ).fetchone()[0]
        if orphans:
            problems.append(f"{orphans} session_part rows without a session_message parent")
    for session_id in session_ids or []:
        if session_row(conn, session_id) is None:
            problems.append(f"session {session_id} missing from session_v2")
        elif conn.execute(
            "SELECT 1 FROM event_sequence WHERE aggregate_id = ?", (session_id,)
        ).fetchone() is None:
            problems.append(f"session {session_id} has no event_sequence row")
    return problems


def missing_event_sequences(conn: sqlite3.Connection) -> list[str]:
    """Sessions without their ``event_sequence`` watermark row — the defect
    that silently breaks the next message append in OpenCode."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT s.id FROM session_v2 s"
            " LEFT JOIN event_sequence e ON e.aggregate_id = s.id"
            " WHERE e.aggregate_id IS NULL ORDER BY s.id"
        ).fetchall()
    ]


def checkpoint_and_backup(db_path: Path) -> Path:
    """Fold the WAL into the main file, then take a timestamped file backup.
    Only ever call this on a working copy the user owns — never on the live
    OpenCode database."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = db_path.with_name(f"{db_path.name}.bak.{stamp}")
    shutil.copy2(db_path, backup)
    return backup
