"""Project identity for the path-derived cases, against OpenCode 2.4.5 ``Project.resolve``.

Since OpenCode 2.4.3 an *unborn* repository (``git init`` with no commit) is
filed under the hash of its canonical directory instead of the ``"global"``
literal (CHANGELOG v2.4.3 "unborn git repository project IDs";
``project.ts:390`` — ``id ?? directoryID(resolve(canonical))``). Mercurial
falls back the same way (``project.ts:433``). ocsm must follow: a session
filed under ``"global"`` is invisible in a 2.4.3+ OpenCode (verified with the
2.4.5 binary: ``session list`` in such a repository only shows the sessions
whose ``project_id`` is the directory hash).

A path-derived id follows the folder — moving or renaming it changes the id
in OpenCode too. The only way to pin one is the ``opencode`` file in the
repository's git common directory, which ``Project.resolve`` reads before any
derived id and ignores when it holds control characters.

Run: ``uv run python -I tests/test_project_identity.py``
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent / "src"))

from ocsm import projectid  # noqa: E402
from ocsm.projectid import resolve_project  # noqa: E402
from runner import run_tests  # noqa: E402


def directory_hash(path: Path) -> str:
    """``directoryID``: ``sha1("directory:" + native realpath)``."""
    return hashlib.sha1(f"directory:{os.path.realpath(os.path.abspath(path))}".encode("utf-8")).hexdigest()


def init_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    return path


def commit(repo: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
        cwd=repo, check=True, capture_output=True,
    )


def root_commit(repo: Path) -> str:
    out = subprocess.run(["git", "rev-list", "--max-parents=0", "HEAD"], cwd=repo, check=True, capture_output=True,
                         text=True, encoding="utf-8").stdout.strip()
    return out


def test_commitless_repository_resolves_to_its_canonical_directory_hash() -> None:
    with tempfile.TemporaryDirectory(prefix="ocsm-test-") as tmp:
        repo = init_repo(Path(tmp, "repo"))
        resolved = resolve_project(repo)
        assert resolved.vcs_type == "git"
        assert resolved.id == directory_hash(repo), \
            f"an unborn repository is filed under its directory hash, got {resolved.id!r}"


def test_mercurial_fallback_is_the_worktree_directory_hash() -> None:
    with tempfile.TemporaryDirectory(prefix="ocsm-test-") as tmp:
        worktree = Path(tmp, "hgrepo")
        dot_hg = worktree / ".hg"
        dot_hg.mkdir(parents=True)
        resolved = projectid._hg_identity(str(dot_hg))
        assert resolved.vcs_type == "hg"
        assert resolved.id == directory_hash(worktree), \
            f"a repository without a root changeset is filed under its directory hash, got {resolved.id!r}"


def test_path_derived_identity_follows_the_folder() -> None:
    """OpenCode hashes the path, so moving the folder changes the id there as well."""
    with tempfile.TemporaryDirectory(prefix="ocsm-test-") as tmp:
        repo = init_repo(Path(tmp, "repo"))
        before = resolve_project(repo).id
        moved = Path(tmp, "moved")
        repo.rename(moved)
        after = resolve_project(moved).id
        assert after == directory_hash(moved), after
        assert after != before, "a path-derived id cannot survive a move (pin one via <git-common-dir>/opencode instead)"
        plain = Path(tmp, "plain")
        plain.mkdir()
        assert resolve_project(plain).id == directory_hash(plain)


def test_repository_with_a_commit_keeps_its_root_commit_id() -> None:
    with tempfile.TemporaryDirectory(prefix="ocsm-test-") as tmp:
        repo = init_repo(Path(tmp, "repo"))
        commit(repo)
        assert resolve_project(repo).id == root_commit(repo)


def test_cached_id_pins_a_repository_across_moves() -> None:
    """``<git-common-dir>/opencode`` outranks every derived id (``project.ts:376-380``)."""
    with tempfile.TemporaryDirectory(prefix="ocsm-test-") as tmp:
        repo = init_repo(Path(tmp, "repo"))
        (repo / ".git" / "opencode").write_text("pinned-project-id\n", encoding="utf-8")
        assert resolve_project(repo).id == "pinned-project-id"
        moved = Path(tmp, "moved")
        repo.rename(moved)
        assert resolve_project(moved).id == "pinned-project-id", "a pinned id survives the move"


def test_corrupt_cached_id_is_ignored() -> None:
    """``cached()`` rejects a value holding control characters (``project.ts:325``)."""
    with tempfile.TemporaryDirectory(prefix="ocsm-test-") as tmp:
        repo = init_repo(Path(tmp, "repo"))
        for corrupt in ("bad\x00id", "bad\nid", "bad\x7fid"):
            (repo / ".git" / "opencode").write_text(corrupt, encoding="utf-8")
            assert resolve_project(repo).id == directory_hash(repo), f"{corrupt!r} must be ignored"
        (repo / ".git" / "opencode").write_text("  trimmed-id  \n", encoding="utf-8")
        assert resolve_project(repo).id == "trimmed-id"


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
