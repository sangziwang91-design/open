import os
import shlex
import sys
import time
from pathlib import Path

import pytest

from agentbridge.domain.enums import FailureCategory, PermissionMode, VerificationStatus
from agentbridge.domain.task import AcceptanceItem, Permissions
from agentbridge.verification.command_verifier import (
    CommandVerifier,
    split_verification_argv,
)


def run(command: str, workspace: Path, *, shell: PermissionMode = PermissionMode.ALLOW):
    permissions = Permissions()
    permissions.shell.mode = shell
    item = AcceptanceItem(id="A1", type="command", command=command)
    return CommandVerifier(timeout_seconds=1).check(
        item, [], workspace, workspace, permissions
    )


def test_shell_pipeline_is_explicitly_permission_gated(tmp_path: Path) -> None:
    if os.name == "nt":
        command = "echo ok | findstr ok"
    else:
        command = f"{shlex.quote(sys.executable)} -c \"print('ok')\" | grep ok"
    assert run(command, tmp_path).status == VerificationStatus.PASS
    denied = run(command, tmp_path, shell=PermissionMode.DENY)
    assert denied.status == VerificationStatus.FAIL
    assert denied.failure_category == FailureCategory.PERMISSION


def test_quoted_shell_operators_do_not_require_shell_permission(
    tmp_path: Path,
) -> None:
    command = f'\"{sys.executable}\" -c \"from pathlib import Path; print(\'ok\')\"'
    result = run(command, tmp_path, shell=PermissionMode.DENY)
    assert result.status == VerificationStatus.PASS


def test_command_timeout_is_bounded_and_recorded(tmp_path: Path) -> None:
    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    command = f'\"{sys.executable}\" \"{script}\"'
    started = time.monotonic()
    result = run(command, tmp_path)
    elapsed = time.monotonic() - started
    assert elapsed < 3
    assert result.status == VerificationStatus.FAIL
    assert result.failure_category == FailureCategory.ACCEPTANCE
    assert "timeout_seconds=1" in result.detail
    assert (tmp_path / "verify-A1.log").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
def test_timeout_kills_descendant_processes(tmp_path: Path) -> None:
    marker = tmp_path / "child-survived.txt"
    child_code = (
        "import time; time.sleep(2); "
        f"open({str(marker)!r}, 'w', encoding='utf-8').write('survived')"
    )
    parent_code = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "time.sleep(10)"
    )
    command = shlex.join([sys.executable, "-c", parent_code])
    result = run(command, tmp_path)
    assert result.status == VerificationStatus.FAIL
    assert "process_tree_terminated" in result.detail
    time.sleep(2.2)
    assert not marker.exists()


def test_invalid_command_quoting_is_input_failure(tmp_path: Path) -> None:
    result = run('"unterminated', tmp_path)
    assert result.status == VerificationStatus.FAIL
    assert result.failure_category == FailureCategory.INPUT


def test_windows_quoted_hidden_test_path_is_not_passed_with_literal_quotes() -> None:
    command = 'python -m pytest -q "C:\\Users\\runner admin\\frozen-tests\\test_logic.py"'
    assert split_verification_argv(command, windows=True) == [
        "python", "-m", "pytest", "-q",
        "C:\\Users\\runner admin\\frozen-tests\\test_logic.py",
    ]
    assert split_verification_argv('python -m pytest -q tests/test_logic.py', windows=True) == [
        "python", "-m", "pytest", "-q", "tests/test_logic.py",
    ]


def test_posix_quoted_hidden_test_path_is_preserved_without_quote_chars() -> None:
    assert split_verification_argv('python -m pytest -q "/tmp/frozen tests/test.py"', windows=False) == [
        "python", "-m", "pytest", "-q", "/tmp/frozen tests/test.py",
    ]



@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree assertion")
def test_windows_timeout_kills_descendant_processes(tmp_path: Path) -> None:
    marker = tmp_path / "windows-child-survived.txt"
    child_code = (
        "import time; time.sleep(2); "
        f"open({str(marker)!r}, 'w', encoding='utf-8').write('survived')"
    )
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    command = f'\"{sys.executable}\" \"{script}\"'
    result = run(command, tmp_path)
    assert result.status == VerificationStatus.FAIL
    assert "process_tree_terminated" in result.detail
    time.sleep(2.2)
    assert not marker.exists()
