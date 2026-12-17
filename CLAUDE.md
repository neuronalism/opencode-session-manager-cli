# OpenCode Sessions Manager (ocsm)

CLI tool for managing OpenCode **2.x** sessions stored in SQLite. Source of
truth: OpenCode **2.4.5** sources at `D:\Code\opencode-src\latest`
(`packages/core/src`: `session/sql.ts`, `session/projector.ts`,
`session/transfer.ts`, `session/blob.ts`, `project.ts`, `bus.ts`,
`database/schema.gen.ts`, `database/path.ts`). `file:line` references in the
code are 2.4.5 line numbers.

**Scope rule (v2)**: ocsm reads and writes ONLY the v2 tables. The legacy
`session` / `message` / `part` / `todo` / `session_share` tables and the
deprecated `project_directory` table are never touched — OpenCode's runtime
ignores them once its one-shot `v1-migration` completes, and the v1→v2
migration itself is OpenCode's job, not ocsm's. v1-format export files
(pre-0.6.0) are rejected with a pointer to the `v1` branch.

## Commands

- `uv run ocsm list project` — list projects (id, vcs, worktree, counts)
- `uv run ocsm list session [--project <path-or-id> | --directory <path>] [--flat|--tree]` — root sessions by default; subagents need `--flat`/`--tree`; `--directory` = the sessions recorded in one folder
- `uv run ocsm verify` — SQL-level health check (integrity, FKs, orphans, `event_sequence` watermarks); replaces the removed `opencode db`
- `uv run ocsm export session --from <id> [--format markdown|json|raw] [--tree|--flat] [--to <dir>|--to-project <path>] [--dry-run]`
- `uv run ocsm export project --from <path-or-id> [...]` — all sessions of a project
- `uv run ocsm export directory --from <path> [...]` — the sessions recorded in one folder (what OpenCode lists when opened there)
- `uv run ocsm import session --file <json> --directory <dir> [--dry-run]` — import one raw payload; `directory` (default cwd) is the destination project
- `uv run ocsm import project --from-dir <dir> --directory <dir> [--dry-run]` — batch import (parent chains resolved by deferring children); a restore — sessions return to the folders they were recorded in
- `uv run ocsm move project --from <old-path-or-id> --to <new-dir> [--dry-run]` — re-place a project's sessions; each keeps its relative subdirectory (`<to>/<path>`, else the target root); sessions in a linked worktree that still belongs to the project stay there
- `uv run ocsm sync project --project <path-or-id> [--on-conflict ask|newer|skip] [--no-delete] [-y] [--dry-run]`
- `uv run ocsm unarchive sessions [--agent <name>]... [--by-agent] [--list] [--include-subagents] [--with-project] [--dry-run]` — clear `session_v2.time_archived` (root sessions by default)
- `uv run ocsm export-then-delete session --from <id> --to <dir>|--to-project <path> [--dry-run]`
- `uv run ocsm export-then-delete project --from <path-or-id> --to <dir> [--vacuum] [--dry-run]`
- `uv run ocsm --db <path>` / `OCSM_DB_PATH` — custom database path
- Python via `uv run python` / `uv run ocsm` only (PATH `python` may be the Store placeholder)

## Project Structure

```
src/ocsm/
  cli.py         # assembly: global --db, verify command, mounts the six subapps
  db.py          # path resolution (XDG_DATA_HOME aware) + FK/busy_timeout connection
  projectid.py   # Project.resolve replication (project identity algorithm)
  queries.py     # v2 storage layer: ALL SQL lives here
  format.py      # rich output + markdown/json/raw serialization
  common.py      # console, confirmation gates, schema gate, shared export walker
  cmd_list.py / cmd_export.py / cmd_import.py / cmd_move.py / cmd_sync.py / cmd_etd.py / cmd_unarchive.py
tests/           # stdlib-only test scripts + v2db.py (2.4.5 DDL fixture) + cli.py (in-process CLI driver)
```

## Database (v2 map)

`{XDG_DATA_HOME}/opencode/opencode.db`:

- `session_v2` — 37-column session rows (real column order from `PRAGMA table_info`; `fork_session_id`/`time_suspended`/`idle_outcome`/`resume_attempts`/… are v2-only). Order key: `time_updated DESC, id DESC`.
- `session_message` — `id` (global PK), `session_id` (FK→session_v2 CASCADE), `type` (`user`/`assistant`/`system`/`idle`/`synthetic`/…), `seq` (**unique per session**), `data` = message object minus `id`/`type`. Assistant parts are inline in `data.content` only where part rows are off (`experimental.part_rows: false`, or OpenCode < 2.4.4).
- `session_part` — assistant part rows, the default storage since OpenCode 2.4.4 (`experimental.part_rows`, on unless a config sets it to false). Reads prefer them over inline content (`history.ts` `withParts`): `queries.session_messages` folds part rows back into `data.content` on export, so payloads carry what OpenCode would read. ocsm's own import writes parts inline, like OpenCode's `session import`.
- `event_sequence` — durable-event watermark per session (`aggregate_id` PK). **Invariant: every session_v2 row needs one, with `seq` ≥ max message seq** — otherwise OpenCode's next append collides on the `(session_id, seq)` unique index. Every ocsm insert maintains it (`insert_session_tree`).
- `project` / `worktree` — registry. `project.worktree` stores the canonical main checkout; `worktree` lists the checkout directories of **VCS projects only** — `Project.persist` returns before registering anything for a plain directory (`project.ts:188`, `if (!project.vcs) return project`), so a 2.4.5 database has no `worktree` rows for non-git projects. `project_directory` is deprecated — do not use. A project's sessions need not sit under the canonical checkout: on a real database 2161 of one project's 2162 sessions lived in a linked worktree's subdirectories, so "outside `project.worktree`" is the normal case, not an anomaly.
- `blob` / `blob_ref` — deduplicated media (`experimental.media_blob`, off by default). A reference is structural, never free text: a user attachment in `files[]` carrying `uri: "media:<sha256>"` instead of `data`, or a `type: "file"` item in a **settled** tool part's `state.content` (`session/blob.ts` `collect`; `uri` must match `^media:[0-9a-f]{64}$`). Exported as payload `blobs` (base64) when referenced; restored on import; released (+ orphan blobs dropped) on delete.
- `event` / `job` — deleted by `aggregate_id`/`session_id` when removing sessions.

Deletion (`delete_session_tree_full`): job rows → blob_ref + orphan blobs →
event/event_sequence → the `session_v2` row itself; children
(session_message/part/inbox/blob_ref/instruction_*) go via ON DELETE CASCADE
(write primitives set `PRAGMA foreign_keys=ON` themselves — cascade never
depends on the caller). Legacy v1 tables are left in place, exactly like
OpenCode's own delete.

## Core Conventions

- **Project identity** (`projectid.resolve_project`) replicates `Project.resolve`: realpath → nearest `.git`/`.hg` marker → git: `origin` remote URL (`sha1("git-remote:host/path")`, host lowercased, `.git`/trailing `/` stripped) > cached `<git-common-dir>/opencode` file (ignored when it holds control characters) > first root commit > **the canonical checkout's `sha1("directory:" + realpath)` for an unborn repository** (`git init` with no commit — OpenCode 2.4.3 replaced the old `"global"` literal with this, and a session filed under `"global"` is invisible in 2.4.3+; verified with the 2.4.5 binary); hg: cached file > first root node > the worktree's directory hash; plain dir: `sha1("directory:" + realpath)`. **Windows gotcha (validated against live rows): the `directory:` hash input uses the backslash native realpath** (`C:\Users\WH` → `afaaaff9…`), while DB columns always store forward slashes (`to_storage_path`). Never "fix" either side. A path-derived id follows the folder — OpenCode hashes the path, so a moved/renamed plain folder or unborn repository is a *new* project there; `move project` re-files its sessions under the new hash and prints the change. Pinning an id takes the `opencode` cache file (OpenCode reads it, never writes it).
- **Placement**: *import session* recomputes `project_id`/`directory`/`path` for the chosen `--directory` and means exactly that directory (`session/transfer.ts` semantics, like OpenCode's `session import`). *import project* and the *sync* pull bring a project's sessions back, so a session whose recorded folder still exists and still belongs to that project returns to it (`queries.recorded_home`; subdirectories and linked worktrees included — the worktree row is registered when needed) — OpenCode's session list shows a session only in the folder it was recorded in, so a project-level `export-then-delete` → `Restore with:` used to move every subdirectory session to the project root in the UI. Sessions of another project, or whose folder is gone, land in `--directory`. *move* keeps each session's relative subdirectory: `<to>/<path>` when the target has that directory, else the target root (still visible, never dangling). A linked worktree is another checkout of the project, not a subdirectory of it: while its directory still resolves to the project, its sessions stay exactly where they are (`cmd_move._kept_worktree`); only sessions of a worktree that is gone or no longer belongs to the project fall back to the target. `--from == --to` is a no-op. `path` = location relative to the resolved worktree root, `""` at the root — OpenCode runs on Bun, whose `path.relative(a, a)` returns `""` (not Node's `"."`), and the TUI session picker lists `project` + `subpath` with exact equality on `session_v2.path` (`dialog-session-list.tsx` → `session.list`; `session/store.ts:166-176` — the `opencode session list` CLI filters by project only), so `"."` hides sessions from the picker (2026-11-15 audit, OpenCode 2.2.6; re-checked against 2.4.5). The picker defaults to listing every session of every project and narrows to the current directory with `ctrl+a`. Message content is NOT rewritten (matches OpenCode's own move). Only VCS projects have subdirectory sessions: a plain folder has no root, every directory under it is a path-hash project of its own, so `move project --from <plain folder>` carries exactly the sessions recorded in that folder. `Project.resolve` shells out to git, so `move` and `import project` resolve once per directory (`queries.Resolver`) — per session it did not finish a dry-run of 2162 sessions in 21 minutes.
- **Project registration**: writes that place sessions also `upsert_project` (insert identity row, on conflict only reconcile `vcs`) + `_reconcile_project` + `register_worktree_rows` — a no-op for plain directories, canonical + linked worktree (strategy `git`) for VCS projects, i.e. exactly what `Project.persist` does (project.ts:150-260): it also clears `time_archived` (a resolved project is active again) and replaces `project.worktree` with the new checkout *only when the previous canonical directory is gone* ("clones share a project ID; only replace a canonical directory that is gone") — a folder that was really moved hands its canonical entry over. Reads/filters only ever `resolve_project` (pure, no writes).
- **`--from`/`--project` resolution** (`queries.project_id_for_reference`): exact `project.id` match first; a directory that still exists is resolved purely; a directory that no longer exists is looked up in the registered `project.worktree` / `worktree` rows — a VCS project's id comes from its remote or root commit and cannot be recomputed from a path that is gone (found with the real 2.4.5 binary: after renaming a repository folder, `move project --from <old path>` answered "No sessions are attached to project <hash>").
- **Scope by folder** (`export directory`, `list session --directory`; `queries.storage_directory`): the sessions whose `directory` column is exactly that folder — the current-directory view of OpenCode's session list, which defaults to every session of every project and narrows with `ctrl+a` — not the folders below it (each is a scope of its own), subagents recorded there included via `--flat`/`--tree`. The folder need not exist anymore. `session_v2.directory` is compared without regard to case (`COLLATE NOCASE`).
- **A project option wants the project folder** (`common.refuse_subdirectory`, `projectid.subdirectory_of_checkout`): every option that means a project — `export project --from`, `export-then-delete project --from`, `list session --project`, `sync project --project`, `move project --from`/`--to` — refuses a real subdirectory of a git/hg checkout and prints the commands that do what was meant (the whole project with its real root, or `export directory` / `list session --directory` for that folder). A subdirectory belongs to the whole project, so accepting it silently acted on everything. A checkout root — the main one or a linked worktree's — is the project folder, and a plain directory is always a project of its own: neither is refused.
- **Todos**: v2 has NO todo table. The snapshot lives in the last `todowrite` tool part (`state.metadata.todos`); markdown exports derive it via `queries.latest_todos`.
- **Export payload**: `{"session": <full session_v2 row>, "messages": [<session_message rows, data parsed, parts merged>], "blobs": [...]?}` — round-trips through `import` with ids/seqs preserved (`time_updated` keeps the original value; OpenCode's own import stamps import time — deliberate divergence so sync ordering stays stable).
- **Windows console**: UTF-8 wrapper + `legacy_windows=False`; tests that rebind `ocsm.common.console` must keep the original referenced (`_console_reference` exists for that) — `tests/cli.py` does it for every module at once.

## Schema Gate

`queries.check_v2_schema(conn, strict=False)` compares `session_v2` and
`session_message` against the column lists ocsm was built from
(`SCHEMA_BASELINE`, OpenCode 2.4.5):

- a **missing** column is fatal for everything;
- an **unknown** column (a newer OpenCode added it) is only *reported* for
  readers — `list` / `export` / `verify` / `--dry-run` are the rescue channel
  and keep working; `common.open_db` prints the note as a warning;
- writers refuse it: `common.require_writable_schema` stops `import` / `move`
  / `sync` / `export-then-delete` before any backup, export or confirmation
  prompt, and the storage-layer write primitives
  (`insert_session_tree` / `move_session` / `delete_session_tree_full`) check
  `strict=True` again themselves. A raw export → delete → import round trip
  would otherwise silently reset the unknown columns to their defaults.

When the gate trips for real, the fix is an ocsm release that knows the new
layout — extend the column lists, re-audit against the new OpenCode sources.

## Import Safety Pipeline

1. Conflict/parent checks (before anything is written)
2. Schema gate (`require_writable_schema`)
3. SQLite WAL checkpoint (`wal_checkpoint(TRUNCATE)`) + timestamped `.bak` backup
4. `insert_session_tree` (register project; insert session_v2 + session_message + blobs + event_sequence watermark)
5. `verify_database` (integrity_check, foreign_key_check, orphans, watermarks)
6. Report + backup path (user deletes backups manually)

`opencode db` no longer exists in 2.x — runtime verification is `ocsm verify`
(SQL level). The full end-to-end check (optional, manual): copy the DB into a
fake `XDG_DATA_HOME` tree and run `opencode --standalone session list
--format json` from a project directory.

## Sync

`sync project --project <path-or-id>` reconciles DB ↔
`<project>/.opencode/raw_conversations/` both ways (v1 algorithm preserved:
manifest `.ocsm-sync.json`, deletion detection precedence, `--on-conflict`,
tree-follows-root, confirmed deletions). DB side filters by `project_id`.
Writes go through the import pipeline; note each storage-layer call commits
its own transaction (no cross-operation rollback — the timestamped backup is
the recovery path).

## Unarchive

`unarchive sessions` clears `session_v2.time_archived` — OpenCode's whole
archive state (a timestamp while archived, `NULL` while live); the session
list shows only the live rows. Nothing else is written: placement, messages,
blob refs and the project registration stay as they are. A **subagent** is a
session with a `parent_id` and is never listed on its own, so the default
selection is the root sessions; `--include-subagents` widens it, `--agent`
and `--by-agent` narrow it (`--by-agent` groups by `session_v2.agent` and
asks which groups to restore first), `--list` prints both kinds without
writing. `--with-project` also clears `project.time_archived` for the
selected sessions' projects — a restored session stays out of the sidebar
while its project row is archived (`Project.persist` does the same when it
resolves the folder again). Writes go through the shared pipeline (schema
gate, backup, `verify_database`); `test_unarchive.py` covers the selection
rules and the schema gate.

## Export-then-delete

Exports first (always raw JSON; `--format markdown` adds markdown), verifies
every file landed, then — gated on re-typing the exact `--from` value in a
TTY (no `-y` bypass) — deletes via `delete_session_tree_full`. Project/worktree
registration rows are never deleted. `project --vacuum` rebuilds the file
afterwards (non-fatal on failure).

The closing `Restore with:` line is a real command, not a sketch
(`cmd_etd._restore_command`): one file → `ocsm import session --file <raw>
--directory <where the session was recorded, or the --to-project directory>`;
a tree or a whole project → `ocsm import project --from-dir <the export dir>
--directory <the project root>`. Paths with spaces are quoted.
`tests/test_etd_hint.py` copies the printed line and runs it. The project
root is the registered canonical checkout while that folder exists, else the
directory of the project's newest root-level session (`cmd_etd._project_directory`)
— the registry can still name a folder that was moved away.

## Testing

- Unit tests, one stdlib-only script per topic — no runner dependency, plain `test_*` functions:
  `uv run python -I tests/test_<name>.py`. Never point a test at the real database.
  - `tests/v2db.py` — throwaway database with the OpenCode 2.4.5 DDL (`database/schema.gen.ts`), raw-payload fixtures.
  - `tests/cli.py` — drives the real `ocsm.cli.app` in-process with every console captured.
  - `test_projectid.py` subpath forms · `test_project_identity.py` identity rules (unborn repositories, cached ids, path-derived ids) · `test_registry.py` project/worktree registration incl. the canonical-directory replacement of `Project.persist` · `test_project_ref.py` a project named by a directory that no longer exists · `test_move.py` where `move project` puts each session (subdirectories, linked worktrees, one resolution per directory) · `test_import_placement.py` where `import project` / the sync pull put a session back (recorded folder, gone folder, other project, worktree; `import session` stays exact) · `test_directory_scope.py` scope by folder and the refusal of a subdirectory where a project folder is expected · `test_media_refs.py` structural `media:` detection · `test_schema_check.py` schema gate (reads warn, writes refuse) · `test_etd_hint.py` the `Restore with:` line, executed for real · `test_markdown.py` markdown rendering · `test_unarchive.py` unarchive selection (root-only default, subagent kind, `--agent`/`--by-agent`, `--with-project`, schema gate).
- Synthetic DB: `uv run python -I .zcode/make_test_db.py <out.db> [--scratch-dir <dir>]` (untracked helper; real column lists, two live-resolved projects, parent/child sessions, todowrite snapshot).
- Real-scale E2E (a working copy ONLY): `.zcode/integration_e2e.py --source-db <db>` copies the database you name — no default, the real one is never assumed — with `mode=ro` + `VACUUM INTO` (nothing is written to the source; pass a file copy unless you deliberately mean the live database). It covers verify/list/export/etd/import/move/sync-dry-run, then `opencode --standalone session list` from project dirs proves visibility and project-id agreement with the real binary. The default CLI mode attaches to the user's live background service, so always use `--standalone` on a sandboxed `XDG_*` tree when checking a copy.
- Checking a claim against the real binary: run it `--standalone` inside a throwaway `XDG_DATA_HOME`/`HOME`/`OPENCODE_DB` tree and read the sandbox database afterwards — e.g. `session list` run from an unborn repository shows only the sessions filed under the directory hash.
- Real-binary E2E: `uv run python -I .zcode/real_binary_e2e/run_e2e.py --opencode <opencode.exe> [--keep]` (untracked helper, about five minutes). It runs the actual executable in a throwaway `HOME`/`XDG_*`/`OPENCODE_DB` tree against a local mock model (`mock_llm.py`, stdlib only — no network, credentials or cost), then checks that ocsm's project ids are the ones OpenCode assigned and reads everything ocsm imported, moved and restored back through `--standalone` API calls, including the TUI session picker's own `project` + `subpath` query. `export-then-delete` runs on a pseudo console (`conpty_run.py`, ConPTY) so the re-type gate is exercised for real. It never opens the real database and removes its sandbox afterwards. Findings that only this kind of run surfaced: same-directory moves dragging linked-worktree sessions out of their worktree, `--from` failing once a repository folder was renamed, a stale canonical directory after a real move, and a per-session `Project.resolve` that did not finish a 2162-session dry-run in 21 minutes.
