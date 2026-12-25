import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agentbridge.domain.enums import (
    ArtifactType,
    FailureCategory,
    VerificationStatus,
)
from agentbridge.domain.task import AcceptanceItem, Permissions
from agentbridge.interpreters.artifact_collector import (
    artifact_for,
    collect_execution_artifacts,
)
from agentbridge.verification.git_verifier import GitDiffVerifier


def test_artifact_path_must_stay_inside_run_directory(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outside = tmp_path / "outside.log"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(ValueError, match="outside run directory"):
        artifact_for("T", "R", outside, ArtifactType.LOG, "test", run_dir)


def test_git_diff_verifier_rejects_tampered_evidence(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    diff_path = run_dir / "git.diff"
    diff_path.write_text("original", encoding="utf-8")
    artifact = artifact_for("T", "R", diff_path, ArtifactType.DIFF, "test", run_dir)
    diff_path.write_text("tampered", encoding="utf-8")
    result = GitDiffVerifier().check(
        AcceptanceItem(id="A1", type="gitdiff"),
        [artifact],
        run_dir,
        tmp_path,
        Permissions(),
    )
    assert result.status == VerificationStatus.UNKNOWN
    assert result.failure_category == FailureCategory.TOOL
    assert "sha256_mismatch" in result.detail


def test_collector_rejects_executor_workspace_switch(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    command = run_dir / "command.txt"
    stdout = run_dir / "stdout.log"
    stderr = run_dir / "stderr.log"
    for path in (command, stdout, stderr):
        path.write_text("", encoding="utf-8")
    raw = {
        "command_path": str(command),
        "stdout_path": str(stdout),
        "stderr_path": str(stderr),
        "workspace": str(tmp_path / "other"),
    }
    with pytest.raises(ValueError, match="different workspace"):
        collect_execution_artifacts("T", "R", raw, run_dir, tmp_path)


def test_git_evidence_includes_staged_unstaged_and_untracked_files(
    tmp_path: Path,
) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is unavailable")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(workspace), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    git("init")
    git("config", "user.email", "agentbridge-test@example.invalid")
    git("config", "user.name", "AgentBridge Test")
    (workspace / "unstaged.txt").write_text("base-unstaged\n", encoding="utf-8")
    (workspace / "staged.txt").write_text("base-staged\n", encoding="utf-8")
    git("add", "unstaged.txt", "staged.txt")
    git("commit", "-m", "baseline")

    (workspace / "unstaged.txt").write_text(
        "unstaged-change\n", encoding="utf-8"
    )
    (workspace / "staged.txt").write_text("staged-change\n", encoding="utf-8")
    git("add", "staged.txt")
    untracked_file = workspace / "new-untracked.txt"
    untracked_file.write_text("untracked-content\n", encoding="utf-8")
    untracked_bytes = untracked_file.read_bytes()

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    artifacts = collect_execution_artifacts(
        "T", "R", {"workspace": str(workspace)}, run_dir, workspace
    )
    diff = next(item for item in artifacts if item.type == ArtifactType.DIFF)
    manifest = next(item for item in artifacts if item.type == ArtifactType.FILE)

    diff_text = Path(diff.path).read_text(encoding="utf-8")
    assert "unstaged-change" in diff_text
    assert "staged-change" in diff_text

    entries = json.loads(Path(manifest.path).read_text(encoding="utf-8"))
    untracked = next(item for item in entries if item["path"] == "new-untracked.txt")
    assert untracked["kind"] == "file"
    assert untracked["sha256"] == hashlib.sha256(
        untracked_bytes
    ).hexdigest()
    assert untracked["size_bytes"] == len(untracked_bytes)
