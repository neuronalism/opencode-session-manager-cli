"""``media:`` blob-reference detection against OpenCode 2.4.5 ``SessionBlob.collect``.

OpenCode never scans message text for ``media:`` strings. A reference is
structural (``session/blob.ts:36-45``): a user attachment in ``files[]``
carrying ``uri: media:<sha256>`` instead of ``data`` (``SessionStored.FileRef``),
or a ``type: "file"`` item in the ``state.content`` of a *settled* tool part
(``completed`` / ``error``) (``SessionStored.ToolFileRef``). The URI must match
``^media:[0-9a-f]{64}$`` (``Prompt.MediaRef``).

ocsm exports and imports must agree with that: a user message or tool output
that merely quotes ``media:<hash>`` is text, not a blob reference — treating
it as one makes raw export fail with "referenced blobs missing" and makes
import insert a ``blob_ref`` no blob backs.

Run: ``uv run python -I tests/test_media_refs.py``
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

import v2db  # noqa: E402
from ocsm import queries  # noqa: E402
from ocsm.common import export_sessions  # noqa: E402
from runner import run_tests  # noqa: E402

HEX_A = "a1" * 32
HEX_B = "b2" * 32
MENTION = f"the log said media:{HEX_A} yesterday"

FILE_REF = {"mime": "image/png", "source": {"type": "inline"}, "name": "a.png", "uri": f"media:{HEX_A}"}
INLINE_FILE = {"mime": "text/plain", "source": {"type": "inline"}, "data": base64.b64encode(b"hi").decode()}
TOOL_FILE = {"type": "file", "mime": "image/png", "uri": f"media:{HEX_B}", "name": "b.png"}


def user(text: str, files: list | None = None, mid: str = "msg_u") -> dict:
    return {"id": mid, "type": "user", "data": {"text": text, "time": {"created": v2db.NOW}, **({"files": files} if files else {})}}


def assistant(parts: list, mid: str = "msg_a") -> dict:
    return {"id": mid, "type": "assistant", "data": {"agent": "build", "model": {"id": "m", "providerID": "p"}, "content": parts}}


def tool(status: str, content) -> dict:
    return {"type": "tool", "id": "call_1", "name": "read", "state": {"status": status, "input": {}, "content": content}}


def blob_payload(digest: str) -> dict:
    raw = bytes.fromhex(digest)[:8]
    return {
        "hash": digest, "mime": "image/png", "bytes": len(raw), "width": None, "height": None,
        "data": base64.b64encode(raw).decode(), "time_created": v2db.NOW,
    }


def payload(messages: list, blobs: list | None = None) -> dict:
    tree = v2db.tree_payload("ses_media", texts=())
    tree["messages"] = [dict(m, session_id="ses_media", seq=i + 1, time_created=v2db.NOW, time_updated=v2db.NOW)
                        for i, m in enumerate(messages)]
    if blobs:
        tree["blobs"] = blobs
    return tree


def blob_refs(conn, session_id: str) -> list[tuple]:
    return conn.execute(
        "SELECT message_id, hash, seq FROM blob_ref WHERE session_id = ? ORDER BY hash", (session_id,)
    ).fetchall()


def test_text_mentioning_a_media_uri_is_not_a_blob_ref() -> None:
    messages = [
        user(MENTION),
        assistant([
            {"type": "text", "text": MENTION},
            {"type": "reasoning", "text": MENTION},
            tool("completed", [{"type": "text", "text": MENTION}]),
        ]),
    ]
    assert queries.message_media_refs(messages) == set(), \
        f"quoted media: strings are text, got {queries.message_media_refs(messages)}"


def test_user_file_ref_is_a_blob_ref() -> None:
    assert queries.message_media_refs([user("look", [FILE_REF, INLINE_FILE])]) == {HEX_A}
    assert queries.message_media_refs([user("plain", [INLINE_FILE])]) == set()


def test_tool_file_ref_is_a_blob_ref_once_settled() -> None:
    for status in ("completed", "error"):
        assert queries.message_media_refs([assistant([tool(status, [TOOL_FILE, {"type": "text", "text": "ok"}])])]) == {HEX_B}, status
    for status in ("running", "streaming"):
        assert queries.message_media_refs([assistant([tool(status, [TOOL_FILE])])]) == set(), status


def test_only_lowercase_hex_sha256_uris_are_refs() -> None:
    for uri in (f"media:{'A1' * 32}", f"media:{HEX_A[:-1]}", f"media:{HEX_A}0", f"media:{HEX_A} ", f"notmedia:{HEX_A}", f"data:image/png;base64,AAAA"):
        bad_file = dict(FILE_REF, uri=uri)
        assert queries.message_media_refs([user("x", [bad_file])]) == set(), repr(uri)
        bad_item = dict(TOOL_FILE, uri=uri)
        assert queries.message_media_refs([assistant([tool("completed", [bad_item])])]) == set(), repr(uri)


def test_tool_file_ref_in_part_rows_is_found_through_session_messages() -> None:
    """Since OpenCode 2.4.4 assistant parts live in ``session_part``; the merged read path must still see the ref."""
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        resolved = queries.resolve_and_register(conn, target)
        tree = payload([assistant([], mid="msg_parts")])
        tree["messages"][0]["data"]["content"] = []
        queries.insert_session_tree(conn, tree, resolved=resolved, target_directory=target)
        conn.execute(
            "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data)"
            " VALUES ('msg_parts', 'ses_media', 0, 'tool', 'call_1', ?, ?, ?)",
            (v2db.NOW, v2db.NOW, v2db.json_text(tool("completed", [TOOL_FILE]))),
        )
        conn.commit()
        merged = queries.session_messages(conn, "ses_media")
        assert merged[0]["data"]["content"][0]["state"]["status"] == "completed", "precondition: part row folded in"
        assert queries.message_media_refs(merged) == {HEX_B}


def test_import_accepts_a_text_mention_without_a_blob() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        resolved = queries.resolve_and_register(conn, target)
        queries.insert_session_tree(conn, payload([user(MENTION)]), resolved=resolved, target_directory=target)
        assert queries.session_row(conn, "ses_media") is not None
        assert blob_refs(conn, "ses_media") == [], "a quoted media: string must not produce a blob_ref row"


def test_import_records_blob_refs_for_structural_refs_only() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        resolved = queries.resolve_and_register(conn, target)
        tree = payload(
            [user("look", [FILE_REF]), assistant([tool("completed", [{"type": "text", "text": MENTION}])])],
            blobs=[blob_payload(HEX_A)],
        )
        queries.insert_session_tree(conn, tree, resolved=resolved, target_directory=target)
        assert [(r["message_id"], r["hash"], r["seq"]) for r in blob_refs(conn, "ses_media")] == [("msg_u", HEX_A, 1)]


def test_import_still_refuses_a_real_ref_without_its_blob() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        resolved = queries.resolve_and_register(conn, target)
        try:
            queries.insert_session_tree(conn, payload([user("look", [FILE_REF])]), resolved=resolved, target_directory=target)
        except queries.OcsmError as e:
            assert "not exported" in str(e), str(e)
        else:
            raise AssertionError("a structural ref with no exported blob must still be refused")
        assert queries.session_row(conn, "ses_media") is None, "nothing may land"


def test_raw_export_of_a_text_mention_succeeds() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        out = workdir / "out"
        resolved = queries.resolve_and_register(conn, target)
        tree = payload([user(MENTION)])
        queries.insert_session_tree(conn, tree, resolved=resolved, target_directory=target)
        paths = export_sessions(conn, [queries.session_row(conn, "ses_media")], to=out, to_project=None, fmt="raw",
                                tree=False, thinking=True, tool_calls="info")
        exported = json.loads(paths[0].read_text(encoding="utf-8"))
        assert exported["messages"][0]["data"]["text"] == MENTION
        assert "blobs" not in exported, "no real ref, no blobs key"


def test_raw_export_carries_the_blob_of_a_real_ref() -> None:
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        out = workdir / "out"
        resolved = queries.resolve_and_register(conn, target)
        queries.insert_session_tree(
            conn, payload([user("look", [FILE_REF])], blobs=[blob_payload(HEX_A)]),
            resolved=resolved, target_directory=target,
        )
        paths = export_sessions(conn, [queries.session_row(conn, "ses_media")], to=out, to_project=None, fmt="raw",
                                tree=False, thinking=True, tool_calls="info")
        exported = json.loads(paths[0].read_text(encoding="utf-8"))
        assert [b["hash"] for b in exported.get("blobs", [])] == [HEX_A]
        assert exported["messages"][0]["data"]["files"][0]["uri"] == f"media:{HEX_A}"


def test_media_refs_survive_a_raw_round_trip() -> None:
    """export → delete → import must restore the blob and its ``blob_ref`` row."""
    with v2db.temp_db() as (conn, _db_path, workdir):
        target = workdir / "plain"
        target.mkdir()
        out = workdir / "out"
        resolved = queries.resolve_and_register(conn, target)
        queries.insert_session_tree(
            conn, payload([user("look", [FILE_REF]), assistant([tool("error", [TOOL_FILE])])],
                          blobs=[blob_payload(HEX_A), blob_payload(HEX_B)]),
            resolved=resolved, target_directory=target,
        )
        paths = export_sessions(conn, [queries.session_row(conn, "ses_media")], to=out, to_project=None, fmt="raw",
                                tree=False, thinking=True, tool_calls="info")
        queries.delete_session_tree_full(conn, "ses_media")
        assert conn.execute("SELECT COUNT(*) FROM blob").fetchone()[0] == 0, "orphan blobs are released"
        queries.insert_session_tree(conn, json.loads(paths[0].read_text(encoding="utf-8")),
                                    resolved=resolved, target_directory=target)
        assert [(r["message_id"], r["hash"]) for r in blob_refs(conn, "ses_media")] == [("msg_u", HEX_A), ("msg_a", HEX_B)]


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
