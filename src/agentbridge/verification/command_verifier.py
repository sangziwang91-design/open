import os
import shlex
import shutil
import signal
import subprocess  # nosec B404
from pathlib import Path
from typing import Any

from agentbridge.domain.artifact import Artifact
from agentbridge.domain.enums import FailureCategory, PermissionMode, VerificationStatus
from agentbridge.domain.task import AcceptanceItem, Permissions
from agentbridge.domain.verification import VerificationResult
from agentbridge.verification.base import Verifier


def _requires_shell(command: str, *, windows: bool) -> bool:
    """Detect shell operators only when they are outside quoted arguments."""
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if quote is not None:
            if not windows and char == "\\" and quote == '"' and index + 1 < len(command):
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in ('"', "'") and (not windows or char == '"'):
            quote = char
        elif (
            (char == "\\" and not windows or char == "^" and windows)
            and index + 1 < len(command)
        ):
            index += 2
            continue
        elif (
            char in "|><;\n"
            or command.startswith("&&", index)
            or command.startswith("||", index)
        ):
            return True
        index += 1
    return False


def split_verification_argv(text: str, *, windows: bool) -> list[str]:
    """Split a trusted acceptance command without leaving quote marks in argv."""
    args = shlex.split(text, posix=not windows)
    if windows:
        return [
            item[1:-1]
            if len(item) >= 2 and item.startswith('"') and item.endswith('"')
            else item
            for item in args
        ]
    return args


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    """Terminate the verifier and descendants started in its private process group."""
    if os.name == "posix":
        killpg = getattr(os, "killpg", None)
        if killpg is None:
            process.kill()
            process.wait()
            return
        try:
            killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        # The parent may exit on SIGTERM while a child ignores it. Escalate
        # against the whole original process group, not only the parent PID.
        try:
            killpg(process.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.wait()
        return

    taskkill = shutil.which("taskkill")
    if taskkill is not None:
        try:
            subprocess.run(  # nosec B603 - fixed OS process-tree cleanup command
                [taskkill, "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


class CommandVerifier(Verifier):
    verifier_id = "command"

    def __init__(
        self,
        timeout_seconds: int = 300,
        evidence_dir: Path | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.evidence_dir = evidence_dir

    def log_path(self, run_dir: Path, check_id: str) -> Path:
        directory = self.evidence_dir or run_dir
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"verify-{check_id}.log"

    def check(
        self,
        item: AcceptanceItem,
        artifacts: list[Artifact],
        run_dir: Path,
        workspace: Path,
        permissions: Permissions,
    ) -> VerificationResult:
        del artifacts
        if item.command is None or not item.command.strip():
            return VerificationResult(
                check_id=item.id,
                status=VerificationStatus.FAIL,
                verifier_id=self.verifier_id,
                failure_category=FailureCategory.INPUT,
                detail="Command acceptance is missing a command",
            )
        use_shell = _requires_shell(item.command, windows=os.name == "nt")
        if use_shell and permissions.shell.mode != PermissionMode.ALLOW:
            return VerificationResult(
                check_id=item.id,
                status=VerificationStatus.FAIL,
                verifier_id=self.verifier_id,
                failure_category=FailureCategory.PERMISSION,
                detail="Shell syntax was blocked by task permissions",
            )
        try:
            if use_shell:
                if os.name == "nt":
                    command = [
                        os.environ.get("COMSPEC", "cmd.exe"),
                        "/d",
                        "/s",
                        "/c",
                        item.command,
                    ]
                else:
                    command = [shutil.which("sh") or "/bin/sh", "-c", item.command]
            else:
                command = split_verification_argv(item.command, windows=os.name == "nt")
                if not command:
                    raise ValueError("command resolved to an empty argument list")
        except ValueError as exc:
            return VerificationResult(
                check_id=item.id,
                status=VerificationStatus.FAIL,
                verifier_id=self.verifier_id,
                failure_category=FailureCategory.INPUT,
                detail=f"Invalid command syntax: {exc}",
            )

        popen_options: dict[str, Any] = {}
        if os.name == "posix":
            popen_options["start_new_session"] = True
        elif hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            popen_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            process = subprocess.Popen(  # nosec B603
                command,
                shell=False,
                cwd=workspace,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **popen_options,
            )
            try:
                stdout, stderr = process.communicate(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(process)
                stdout, stderr = process.communicate()
                log_path = self.log_path(run_dir, item.id)
                log_path.write_text((stdout or "") + (stderr or ""), encoding="utf-8")
                return VerificationResult(
                    check_id=item.id,
                    status=VerificationStatus.FAIL,
                    verifier_id=self.verifier_id,
                    failure_category=FailureCategory.ACCEPTANCE,
                    detail=f"timeout_seconds={self.timeout_seconds}; process_tree_terminated",
                )
        except OSError as exc:
            return VerificationResult(
                check_id=item.id,
                status=VerificationStatus.FAIL,
                verifier_id=self.verifier_id,
                failure_category=FailureCategory.ENVIRONMENT,
                detail=str(exc),
            )

        log_path = self.log_path(run_dir, item.id)
        log_path.write_text((stdout or "") + (stderr or ""), encoding="utf-8")
        passed = process.returncode == item.expected_exit_code
        return VerificationResult(
            check_id=item.id,
            status=VerificationStatus.PASS if passed else VerificationStatus.FAIL,
            verifier_id=self.verifier_id,
            failure_category=None if passed else FailureCategory.ACCEPTANCE,
            detail=f"exit_code={process.returncode}; expected={item.expected_exit_code}",
        )
