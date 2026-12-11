"""Markdown rendering of the non-dialogue message types.

OpenCode 2.4.5 records several message types that carry no ``User``/``Assistant``
content: turn markers (``idle``), switch markers (``agent-switched`` /
``model-switched`` / ``location-switched``), model-facing context
(``synthetic`` / ``skill``) and user-run shells (``shell``). The transcript must
render them the way the TUI does (``packages/tui/src/routes/session/index.tsx``
``SessionMessageView``): switch and interrupt markers as one status line, an
``idle`` marker only when it carries an error, context messages with their
text — never a raw JSON dump.

Run: ``uv run python -I tests/test_markdown.py``
"""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

from ocsm.format import session_to_markdown  # noqa: E402
from runner import run_tests  # noqa: E402

SESSION = {"id": "ses_1", "directory": "D:/proj", "time_created": 0, "time_updated": 0}


def md(*messages, **options) -> str:
    return session_to_markdown(SESSION, list(messages), **options)


def message(mtype: str, data: dict) -> dict:
    return {"id": f"msg_{mtype}", "type": mtype, "data": data}


def test_idle_with_an_error_renders_the_error() -> None:
    text = md(message("idle", {"outcome": "failed", "error": {"type": "ProviderError", "message": "rate limited"},
                               "time": {"created": 1}}))
    assert "```json" not in text, text
    assert "## Error" in text and "ProviderError: rate limited" in text, text


def test_successful_idle_marker_is_omitted() -> None:
    """The TUI shows nothing for a settled turn; the transcript already shows where turns end."""
    text = md(message("idle", {"outcome": "succeeded", "time": {"created": 1}}))
    assert "idle" not in text and "succeeded" not in text, text
    assert text.count("---") == 1, f"only the header separator may remain, got:\n{text}"


def test_interrupted_idle_marker_is_a_status_line() -> None:
    text = md(message("idle", {"outcome": "interrupted", "time": {"created": 1}}))
    assert "> Interrupted" in text and "```json" not in text, text


def test_agent_switch_is_a_status_line() -> None:
    both = md(message("agent-switched", {"agent": "plan", "previous": "build", "time": {"created": 1}}))
    assert "> Switched agent from build to plan" in both and "```json" not in both, both
    only = md(message("agent-switched", {"agent": "plan", "time": {"created": 1}}))
    assert "> Switched agent to plan" in only, only


def test_model_switch_is_a_status_line() -> None:
    switched = md(message("model-switched", {"model": {"providerID": "openai", "id": "gpt-5"},
                                             "previous": {"providerID": "anthropic", "id": "claude"},
                                             "time": {"created": 1}}))
    assert "> Switched model to openai/gpt-5" in switched and "```json" not in switched, switched
    variant = md(message("model-switched", {"model": {"providerID": "openai", "id": "gpt-5", "variant": "high"},
                                            "previous": {"providerID": "openai", "id": "gpt-5"},
                                            "time": {"created": 1}}))
    assert "> Switched variant to high" in variant, variant


def test_location_switch_is_a_status_line() -> None:
    text = md(message("location-switched", {"location": {"directory": "D:/new"}, "projectID": "p", "subpath": "src",
                                            "previous": {"location": {"directory": "D:/old"}, "projectID": "p"},
                                            "time": {"created": 1}}))
    assert "> Moved to D:/new" in text and "```json" not in text, text


def test_synthetic_renders_description_and_text() -> None:
    text = md(message("synthetic", {"text": "Subagent explore reported: done.", "description": "Subagent finished",
                                    "metadata": {"source": "subagent"}, "time": {"created": 1}}))
    assert "```json" not in text, text
    assert "## Synthetic — Subagent finished" in text, text
    assert "Subagent explore reported: done." in text, text
    bare = md(message("synthetic", {"text": "Background note.", "time": {"created": 1}}))
    assert "## Synthetic" in bare and "Background note." in bare and "## Synthetic —" not in bare, bare


def test_skill_renders_name_and_text() -> None:
    text = md(message("skill", {"skill": "pdf", "name": "pdf", "text": "Use pdftotext for extraction.",
                                "time": {"created": 1}}))
    assert "```json" not in text and "## Skill: pdf" in text and "Use pdftotext for extraction." in text, text


def test_shell_renders_command_status_and_output() -> None:
    text = md(message("shell", {"shellID": "sh_1", "command": "echo hi", "status": "exited", "exit": 0,
                                "output": {"output": "hi\n", "cursor": 3, "size": 3, "truncated": False},
                                "time": {"created": 1, "completed": 2}}))
    assert "```json" not in text, text
    assert "## Shell — exited (exit 0)" in text, text
    assert "```\n$ echo hi\n```" in text and "```\nhi\n```" in text, text
    running = md(message("shell", {"shellID": "sh_2", "command": "sleep 9", "status": "running",
                                   "time": {"created": 1}}))
    assert "## Shell — running" in running and "$ sleep 9" in running and "exit" not in running, running


def test_failed_compaction_renders_its_error() -> None:
    failed = md(message("compaction", {"status": "failed", "reason": "auto",
                                       "error": {"type": "ProviderError", "message": "context too long"},
                                       "time": {"created": 1}}))
    assert "## Compaction" in failed and "ProviderError: context too long" in failed, failed
    aborted = md(message("compaction", {"status": "failed", "reason": "manual",
                                        "error": {"type": "aborted", "message": "aborted by user"},
                                        "time": {"created": 1}}))
    assert "## Compaction" in aborted and "aborted by user" not in aborted, aborted


def test_dialogue_rendering_is_unchanged() -> None:
    text = md(
        {"id": "msg_u", "type": "user", "data": {"text": "hello"}},
        {"id": "msg_a", "type": "assistant", "data": {
            "agent": "build", "model": {"id": "m", "providerID": "p"}, "time": {"created": 1, "completed": 2},
            "content": [{"type": "text", "text": "hi"}, {"type": "tool", "name": "bash", "state": {"status": "completed", "input": {}}}],
        }},
        {"id": "msg_s", "type": "system", "data": {"text": "rules updated"}},
    )
    assert "## User\n\nhello" in text and "## Assistant (build · m · 0.0s)" in text, text
    assert "hi\n\n" in text and "**Tool: bash** [completed]" in text and "## System\n\nrules updated" in text, text


def test_unknown_message_type_still_dumps_json() -> None:
    """A type a newer OpenCode adds must not disappear from the transcript."""
    text = md(message("brand-new", {"foo": "bar"}))
    assert "## brand-new" in text and '```json\n{\n  "foo": "bar"\n}' in text, text


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
