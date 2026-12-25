from threading import Event, Thread
from pathlib import Path

from agentbridge.domain.enums import TaskState
from agentbridge.executors.fake import FakeExecutor
from agentbridge.services.execution_service import ExecutionService
from agentbridge.services.verification_service import VerificationService
from agentbridge.verification.command_verifier import CommandVerifier
from tests.test_execution_service import prepared


def test_verification_command_does_not_hold_sqlite_write_lock(
    database, tmp_path: Path, monkeypatch
) -> None:
    task, runtime = prepared(database)
    assert ExecutionService(database, tmp_path / "runs").run(
        runtime, task, FakeExecutor()
    )

    entered = Event()
    release = Event()
    errors: list[BaseException] = []
    original_check = CommandVerifier.check

    def blocked_check(self, item, artifacts, run_dir, workspace, permissions):
        entered.set()
        if not release.wait(timeout=10):
            raise TimeoutError("test did not release verifier")
        return original_check(self, item, artifacts, run_dir, workspace, permissions)

    monkeypatch.setattr(CommandVerifier, "check", blocked_check)

    def verify() -> None:
        try:
            VerificationService(database, tmp_path / "runs").verify(runtime, task)
        except BaseException as exc:  # captured for assertion in the test thread
            errors.append(exc)

    worker = Thread(target=verify)
    worker.start()
    try:
        assert entered.wait(timeout=5)
        connection = database.connect()
        try:
            connection.execute("PRAGMA busy_timeout = 100")
            connection.execute("BEGIN IMMEDIATE")
            connection.rollback()
        finally:
            connection.close()
    finally:
        release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert not errors
    assert runtime.state == TaskState.COMPLETED
