"""Tests for filesystem and git-worktree copy-on-write shadow sandbox."""

import subprocess
from pathlib import Path

import pytest

from spectx import (
    ContractRegistry,
    ExecutionPlan,
    PlanStep,
    PostCondition,
    ReversibilityClass,
    SideEffectTier,
    SpecTxEngine,
    ToolContract,
    TxState,
    WriteAheadLog,
)
from spectx.sandbox import FSShadowSandbox


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    (repo_dir / "config.yaml").write_text("env: prod\nretries: 3\n", encoding="utf-8")
    (repo_dir / "obsolete.txt").write_text("remove me\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)


def _make_fs_engine(tmp_path: Path, prod_dir: Path) -> tuple[SpecTxEngine, FSShadowSandbox]:
    reg = ContractRegistry()
    reg.register_many(
        [
            ToolContract(
                name="fs_write",
                adapter="fs",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
            ),
            ToolContract(
                name="fs_delete",
                adapter="fs",
                reversibility=ReversibilityClass.REVERSIBLE,
                side_effect_tier=SideEffectTier.LOCAL_REVERSIBLE,
            ),
        ]
    )
    sandbox = FSShadowSandbox(prod_dir, shadow_root=tmp_path / "fs-shadows")
    engine = SpecTxEngine(
        registry=reg,
        wal=WriteAheadLog(tmp_path / "wal.sqlite"),
        fs_sandbox=sandbox,
    )
    return engine, sandbox


def test_git_worktree_shadow_commit_and_cleanup(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    engine, sandbox = _make_fs_engine(tmp_path, repo_dir)

    used_worktree: list[bool] = []
    plan = ExecutionPlan(
        tx_id="tx-fs-commit",
        steps=[
            PlanStep(
                step_id="update_cfg",
                tool="fs_write",
                args={"path": "config.yaml", "content": "env: prod\nretries: 5\n"},
            ),
            PlanStep(
                step_id="add_notes",
                tool="fs_write",
                args={"path": "docs/notes.md", "content": "# Release\n"},
            ),
            PlanStep(
                step_id="rm_old",
                tool="fs_delete",
                args={"path": "obsolete.txt"},
            ),
        ],
        post_conditions=[
            PostCondition(
                name="config_valid",
                adapter="fs",
                path="config.yaml",
                predicate=lambda text: text is not None and "retries: 5" in text,
            ),
            PostCondition(
                name="record_mode",
                adapter="fs",
                predicate=lambda diff: (used_worktree.append(sandbox.uses_git_worktree) or True)
                and "docs/notes.md" in diff.created,
            ),
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.COMMITTED
    assert used_worktree == [True]
    assert (repo_dir / "config.yaml").read_text(encoding="utf-8") == "env: prod\nretries: 5\n"
    assert (repo_dir / "docs/notes.md").read_text(encoding="utf-8") == "# Release\n"
    assert not (repo_dir / "obsolete.txt").exists()

    # No lingering worktrees after commit.
    wt = subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert wt.stdout.count("worktree ") == 1


def test_git_worktree_shadow_abort_preserves_production(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    engine, _ = _make_fs_engine(tmp_path, repo_dir)

    plan = ExecutionPlan(
        tx_id="tx-fs-abort",
        steps=[
            PlanStep(
                step_id="corrupt_cfg",
                tool="fs_write",
                args={"path": "config.yaml", "content": "env: broken\n"},
            ),
            PlanStep(
                step_id="rm_old",
                tool="fs_delete",
                args={"path": "obsolete.txt"},
            ),
        ],
        post_conditions=[
            PostCondition(
                name="must_keep_prod_env",
                adapter="fs",
                path="config.yaml",
                predicate=lambda text: text is not None and "env: prod" in text,
            )
        ],
    )

    outcome = engine.execute(plan)
    assert outcome.state is TxState.ABORTED
    assert (repo_dir / "config.yaml").read_text(encoding="utf-8") == "env: prod\nretries: 3\n"
    assert (repo_dir / "obsolete.txt").exists()


def test_non_git_directory_fallback_and_path_escape_guard(tmp_path: Path) -> None:
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    (plain_dir / "hello.txt").write_text("v1", encoding="utf-8")

    sandbox = FSShadowSandbox(plain_dir, shadow_root=tmp_path / "shadows")
    sandbox.begin("tx-plain")
    assert not sandbox.uses_git_worktree
    with pytest.raises(ValueError, match="Path escape blocked"):
        sandbox.write_file("../escape.txt", "bad")
    sandbox.write_file("hello.txt", "v2")
    sandbox.discard()
    assert (plain_dir / "hello.txt").read_text(encoding="utf-8") == "v1"
