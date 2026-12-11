"""Synthetic OpenCode v2 database for the ocsm test scripts — stdlib only.

The DDL is copied from ``packages/core/src/database/schema.gen.ts`` of the
OpenCode 2.4.5 sources (``D:\\Code\\opencode-src\\latest``), limited to the
tables ocsm touches, so the tests run against the same NOT NULL / DEFAULT /
FOREIGN KEY / UNIQUE constraints as a migrated real database.

Nothing here opens the real OpenCode database: every database is a fresh file
inside a ``tempfile`` directory owned by the test.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE `event_sequence` (
  `aggregate_id` text PRIMARY KEY,
  `seq` integer NOT NULL,
  `owner_id` text
);
CREATE TABLE `event` (
  `id` text PRIMARY KEY,
  `aggregate_id` text NOT NULL,
  `seq` integer NOT NULL,
  `created` integer DEFAULT 0 NOT NULL,
  `type` text NOT NULL,
  `data` text NOT NULL,
  CONSTRAINT `fk_event_aggregate_id_event_sequence_aggregate_id_fk` FOREIGN KEY (`aggregate_id`) REFERENCES `event_sequence`(`aggregate_id`) ON DELETE CASCADE
);
CREATE UNIQUE INDEX `event_aggregate_seq_idx` ON `event` (`aggregate_id`, `seq`);
CREATE TABLE `job` (
  `notification_id` text PRIMARY KEY,
  `id` text NOT NULL,
  `session_id` text NOT NULL,
  `child_session_id` text,
  `kind` text NOT NULL,
  `title` text,
  `status` text NOT NULL,
  `output` text,
  `error` text,
  `recovery` text NOT NULL,
  `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL
);
CREATE TABLE `project` (
  `id` text PRIMARY KEY,
  `worktree` text NOT NULL,
  `vcs` text,
  `name` text,
  `icon_url` text,
  `icon_url_override` text,
  `icon_color` text,
  `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL,
  `time_initialized` integer,
  `time_active` integer DEFAULT 0 NOT NULL,
  `time_archived` integer,
  `sandboxes` text NOT NULL,
  `commands` text
);
CREATE TABLE `worktree` (
  `project_id` text NOT NULL,
  `directory` text NOT NULL,
  `strategy` text,
  `time_created` integer NOT NULL,
  CONSTRAINT `worktree_pk` PRIMARY KEY(`project_id`, `directory`),
  CONSTRAINT `fk_worktree_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
);
CREATE TABLE `blob` (
  `hash` text PRIMARY KEY,
  `mime` text NOT NULL,
  `bytes` integer NOT NULL,
  `width` integer,
  `height` integer,
  `data` blob NOT NULL,
  `time_created` integer NOT NULL
);
CREATE TABLE `blob_ref` (
  `session_id` text NOT NULL,
  `message_id` text NOT NULL,
  `hash` text NOT NULL,
  `seq` integer NOT NULL,
  CONSTRAINT `blob_ref_pk` PRIMARY KEY(`session_id`, `message_id`, `hash`),
  CONSTRAINT `fk_blob_ref_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE,
  CONSTRAINT `fk_blob_ref_hash_blob_hash_fk` FOREIGN KEY (`hash`) REFERENCES `blob`(`hash`) ON DELETE CASCADE
);
CREATE INDEX `blob_ref_hash_idx` ON `blob_ref` (`hash`);
CREATE TABLE `instruction_blob` (
  `hash` text PRIMARY KEY,
  `value` text
);
CREATE TABLE `instruction_entry` (
  `session_id` text NOT NULL,
  `key` text NOT NULL,
  `value` text,
  `removed` integer DEFAULT false NOT NULL,
  `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL,
  CONSTRAINT `instruction_entry_pk` PRIMARY KEY(`session_id`, `key`),
  CONSTRAINT `fk_instruction_entry_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
);
CREATE TABLE `instruction_state` (
  `session_id` text PRIMARY KEY,
  `epoch_start` integer NOT NULL,
  `through_seq` integer NOT NULL,
  `initial_values` text NOT NULL,
  `current_values` text NOT NULL,
  CONSTRAINT `fk_instruction_state_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
);
CREATE TABLE `session_inbox` (
  `id` text PRIMARY KEY,
  `session_id` text NOT NULL,
  `type` text NOT NULL,
  `payload` text NOT NULL,
  `delivery` text NOT NULL,
  `wake_on_restart` integer DEFAULT false NOT NULL,
  `enqueued_seq` integer NOT NULL,
  `time_created` integer NOT NULL,
  CONSTRAINT `fk_session_inbox_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
);
CREATE UNIQUE INDEX `session_inbox_session_enqueued_seq_idx` ON `session_inbox` (`session_id`, `enqueued_seq`);
CREATE TABLE `session_message` (
  `id` text PRIMARY KEY,
  `session_id` text NOT NULL,
  `type` text NOT NULL,
  `seq` integer NOT NULL,
  `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL,
  `data` text NOT NULL,
  CONSTRAINT `fk_session_message_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
);
CREATE UNIQUE INDEX `session_message_session_seq_idx` ON `session_message` (`session_id`, `seq`);
CREATE TABLE `session_part` (
  `message_id` text NOT NULL,
  `session_id` text NOT NULL,
  `ordinal` integer NOT NULL,
  `type` text NOT NULL,
  `call_id` text,
  `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL,
  `data` text NOT NULL,
  CONSTRAINT `session_part_pk` PRIMARY KEY(`message_id`, `ordinal`),
  CONSTRAINT `fk_session_part_message_id_session_message_id_fk` FOREIGN KEY (`message_id`) REFERENCES `session_message`(`id`) ON DELETE CASCADE,
  CONSTRAINT `fk_session_part_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
);
CREATE TABLE `session_v2` (
  `id` text PRIMARY KEY,
  `project_id` text NOT NULL,
  `workspace_id` text,
  `parent_id` text,
  `fork_session_id` text,
  `fork_boundary` text,
  `slug` text NOT NULL,
  `directory` text NOT NULL,
  `path` text,
  `title` text,
  `version` text NOT NULL,
  `share_url` text,
  `summary_additions` integer,
  `summary_deletions` integer,
  `summary_files` integer,
  `summary_diffs` text,
  `metadata` text,
  `cost` real DEFAULT 0 NOT NULL,
  `tokens_input` integer DEFAULT 0 NOT NULL,
  `tokens_output` integer DEFAULT 0 NOT NULL,
  `tokens_reasoning` integer DEFAULT 0 NOT NULL,
  `tokens_cache_read` integer DEFAULT 0 NOT NULL,
  `tokens_cache_write` integer DEFAULT 0 NOT NULL,
  `revert` text,
  `permission` text,
  `agent` text,
  `model` text,
  `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL,
  `time_busy` integer,
  `time_idle` integer,
  `time_viewed` integer,
  `idle_outcome` text,
  `time_compacting` integer,
  `time_archived` integer,
  `time_suspended` integer,
  `resume_attempts` integer DEFAULT 0 NOT NULL,
  CONSTRAINT `fk_session_v2_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
);
CREATE INDEX `session_v2_project_idx` ON `session_v2` (`project_id`);
"""

NOW = 1_781_000_000_000


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Create the v2 schema in a new database file and open it like ocsm does."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def open_existing(db_path: Path | str) -> sqlite3.Connection:
    """Open a database :func:`temp_db` already created, without touching its schema."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def temp_db(prefix: str = "ocsm-test-") -> Iterator[tuple[sqlite3.Connection, Path, Path]]:
    """Yield ``(conn, db_path, workdir)`` for a throwaway database.

    The connection is closed before the directory is removed — Windows refuses
    to delete a database file that is still open.
    """
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        db_path = Path(tmp, "opencode.db")
        conn = connect(db_path)
        try:
            yield conn, db_path, Path(tmp)
        finally:
            conn.close()


def session_payload(session_id: str, project_id: str = "proj_test", directory: str = "D:/proj", **columns) -> dict:
    """A raw-export ``session`` object: all 37 ``session_v2`` columns.

    Keyword arguments override individual columns.
    """
    from ocsm.queries import SESSION_V2_COLUMNS

    row = {name: None for name in SESSION_V2_COLUMNS}
    row.update(
        id=session_id, project_id=project_id, slug=session_id.replace("_", "-"), directory=directory, path="",
        title=f"title of {session_id}", version="2.4.5-test", cost=0.0, tokens_input=0, tokens_output=0,
        tokens_reasoning=0, tokens_cache_read=0, tokens_cache_write=0, time_created=NOW, time_updated=NOW,
        resume_attempts=0,
    )
    row.update(columns)
    return row


def message_payload(message_id: str, session_id: str, seq: int, mtype: str, data: dict, *, created: int = NOW) -> dict:
    """A raw-export ``messages`` entry as ``ocsm export --format raw`` writes it."""
    return {
        "id": message_id, "session_id": session_id, "type": mtype, "seq": seq,
        "time_created": created, "time_updated": created, "data": data,
    }


def tree_payload(session_id: str, *, project_id: str = "proj_test", directory: str = "D:/proj", parent_id=None,
                 texts: tuple[str, ...] = ("hello", "hi there")) -> dict:
    """A small user/assistant tree: ``texts[0]`` as the user turn, ``texts[1]`` as the reply."""
    session = session_payload(session_id, project_id, directory, parent_id=parent_id)
    messages = []
    if texts:
        messages.append(message_payload(f"msg_{session_id}_u", session_id, 1, "user", {"text": texts[0], "time": {"created": NOW}}))
    if len(texts) > 1:
        messages.append(
            message_payload(
                f"msg_{session_id}_a", session_id, 2, "assistant",
                {
                    "agent": "build", "model": {"id": "m", "providerID": "p"},
                    "content": [{"type": "text", "text": texts[1]}],
                    "time": {"created": NOW, "completed": NOW + 500},
                },
            )
        )
    return {"session": session, "messages": messages}


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
