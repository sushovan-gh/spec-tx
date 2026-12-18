"""Git-worktree and isolated directory copy-on-write shadow sandbox."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from spectx.contracts import PostCondition, VerificationResult


@dataclass(frozen=True)
class FSDiff:
    created: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.created or self.modified or self.deleted)


def _snapshot_files(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for fname in filenames:
            full = Path(dirpath) / fname
            if full.is_symlink():
                continue
            rel = full.relative_to(root).as_posix()
            snap[rel] = full.read_bytes()
    return snap


class FSShadowSandbox:
    """Shadow filesystem sandbox supporting git worktrees and directory snapshots."""

    def __init__(
        self,
        prod_dir: str | Path,
        shadow_root: str | Path | None = None,
        *,
        strategy: Literal["auto", "git_worktree", "overlayfs", "copy"] = "auto",
    ) -> None:
        self.prod_dir = Path(prod_dir).resolve()
        self.shadow_root = Path(shadow_root).resolve() if shadow_root else self.prod_dir.parent
        self.strategy = strategy
        self._shadow_dir: Path | None = None
        self._is_git_worktree: bool = False
        self._active_strategy: str | None = None
        self._baseline: dict[str, bytes] = {}

    @property
    def active(self) -> bool:
        return self._shadow_dir is not None

    @property
    def shadow_dir(self) -> Path | None:
        return self._shadow_dir

    @property
    def uses_git_worktree(self) -> bool:
        return self._is_git_worktree

    @property
    def active_strategy(self) -> str | None:
        return self._active_strategy

    def _can_use_overlayfs(self) -> bool:
        return os.geteuid() == 0 and Path("/proc/filesystems").exists() and "overlay" in Path("/proc/filesystems").read_text(encoding="utf-8")

    def _can_use_git_worktree(self) -> bool:
        if not (self.prod_dir / ".git").exists():
            return False
        res = subprocess.run(
            ["git", "-C", str(self.prod_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0

    def begin(self, tx_id: str) -> Path:
        if self._shadow_dir is not None:
            raise RuntimeError("FSShadowSandbox is already active")

        self.prod_dir.mkdir(parents=True, exist_ok=True)
        self.shadow_root.mkdir(parents=True, exist_ok=True)
        self._baseline = _snapshot_files(self.prod_dir)

        shadow_parent = Path(
            tempfile.mkdtemp(prefix=f"spectx-fs-{tx_id}-", dir=self.shadow_root)
        )
        target = shadow_parent / "worktree"

        use_worktree = self.strategy == "git_worktree" or (
            self.strategy in ("auto", "overlayfs") and self._can_use_git_worktree()
        )
        if use_worktree and self._can_use_git_worktree():
            res = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.prod_dir),
                    "worktree",
                    "add",
                    "--detach",
                    str(target),
                    "HEAD",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                self._is_git_worktree = True
                self._active_strategy = "git_worktree"
                self._shadow_dir = target
                # Sync any dirty/untracked files from prod_dir into shadow worktree.
                self._sync_baseline_into_shadow()
                return self._shadow_dir

        self._is_git_worktree = False
        self._active_strategy = "copy"
        shutil.copytree(
            self.prod_dir,
            target,
            ignore=shutil.ignore_patterns(".git"),
        )
        self._shadow_dir = target
        return self._shadow_dir

    def _sync_baseline_into_shadow(self) -> None:
        assert self._shadow_dir is not None
        shadow_files = _snapshot_files(self._shadow_dir)
        for rel, data in self._baseline.items():
            if shadow_files.get(rel) != data:
                dest = self._shadow_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
        for rel in set(shadow_files) - set(self._baseline):
            (self._shadow_dir / rel).unlink(missing_ok=True)

    def _resolve_shadow_path(self, rel_path: str) -> Path:
        if self._shadow_dir is None:
            raise RuntimeError("FSShadowSandbox.begin() must be called first")
        candidate = (self._shadow_dir / rel_path).resolve()
        if self._shadow_dir.resolve() not in candidate.parents and candidate != self._shadow_dir.resolve():
            raise ValueError(f"Path escape blocked: {rel_path}")
        return candidate

    def write_file(self, rel_path: str, content: str) -> str:
        target = self._resolve_shadow_path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return rel_path

    def delete_file(self, rel_path: str) -> str:
        target = self._resolve_shadow_path(rel_path)
        if target.exists():
            target.unlink()
        return rel_path

    def read_file(self, rel_path: str) -> str:
        target = self._resolve_shadow_path(rel_path)
        return target.read_text(encoding="utf-8")

    def diff(self) -> FSDiff:
        if self._shadow_dir is None:
            raise RuntimeError("FSShadowSandbox.begin() must be called first")
        current = _snapshot_files(self._shadow_dir)
        base_keys = set(self._baseline)
        curr_keys = set(current)
        created = sorted(curr_keys - base_keys)
        deleted = sorted(base_keys - curr_keys)
        modified = sorted(
            k for k in (base_keys & curr_keys) if self._baseline[k] != current[k]
        )
        return FSDiff(created=created, modified=modified, deleted=deleted)

    def verify(self, conditions: list[PostCondition]) -> list[VerificationResult]:
        if self._shadow_dir is None:
            raise RuntimeError("FSShadowSandbox.begin() must be called first")
        current_diff = self.diff()
        results: list[VerificationResult] = []
        for cond in conditions:
            if cond.adapter != "fs":
                continue
            try:
                if cond.path:
                    target = self._resolve_shadow_path(cond.path)
                    payload = target.read_text(encoding="utf-8") if target.exists() else None
                    passed = bool(cond.predicate(payload))
                    detail = f"path '{cond.path}' exists={target.exists()}"
                else:
                    passed = bool(cond.predicate(current_diff))
                    detail = (
                        f"diff created={len(current_diff.created)} "
                        f"modified={len(current_diff.modified)} "
                        f"deleted={len(current_diff.deleted)}"
                    )
            except Exception as exc:
                passed = False
                detail = f"verification error: {exc}"
            results.append(
                VerificationResult(
                    name=cond.name,
                    adapter="fs",
                    passed=passed,
                    detail=detail,
                )
            )
        return results

    def commit(self) -> FSDiff:
        if self._shadow_dir is None:
            raise RuntimeError("FSShadowSandbox is not active")
        changes = self.diff()
        for rel in changes.created + changes.modified:
            src = self._shadow_dir / rel
            dst = self.prod_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.parent / f".{dst.name}.spectx.tmp"
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        for rel in changes.deleted:
            dst = self.prod_dir / rel
            if dst.exists():
                dst.unlink()
        self.discard()
        return changes

    def discard(self) -> None:
        if self._shadow_dir is None:
            return
        shadow_parent = self._shadow_dir.parent
        if self._is_git_worktree:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.prod_dir),
                    "worktree",
                    "remove",
                    "--force",
                    str(self._shadow_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        if shadow_parent.exists():
            shutil.rmtree(shadow_parent, ignore_errors=True)
        if self._is_git_worktree:
            subprocess.run(
                ["git", "-C", str(self.prod_dir), "worktree", "prune"],
                capture_output=True,
                text=True,
                check=False,
            )
        self._shadow_dir = None
        self._is_git_worktree = False
        self._active_strategy = None
        self._baseline = {}
