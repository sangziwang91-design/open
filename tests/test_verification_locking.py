from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from agentbridge.domain.enums import TaskState
from agentbridge.errors import VerificationAlreadyClaimedError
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
    original_check = CommandVerifier.check

    def blocked_check(self, item, artifacts, run_dir, workspace, permissions):
        entered.set()
        if not release.wait(timeout=10):
            raise TimeoutError("test did not release verifier")
        return original_check(self, item, artifacts, run_dir, workspace, permissions)

    monkeypatch.setattr(CommandVerifier, "check", blocked_check)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            VerificationService(database, tmp_path / "runs").verify,
            runtime,
            task,
        )
        try:
            assert entered.wait(timeout=5)
            with pytest.raises(VerificationAlreadyClaimedError):
                VerificationService(database, tmp_path / "runs").verify(
                    runtime.model_copy(deep=True), task
                )
            connection = database.connect()
            try:
                connection.execute("PRAGMA busy_timeout = 100")
                connection.execute("BEGIN IMMEDIATE")
                connection.rollback()
            finally:
                connection.close()
        finally:
            release.set()
        future.result(timeout=10)

    assert runtime.state == TaskState.COMPLETED



def test_stale_verification_claim_is_reclaimed_after_worker_crash(
    database, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    from agentbridge.domain.enums import TaskState
    from agentbridge.persistence.repository import AgentRepository
    from agentbridge.persistence.unit_of_work import UnitOfWork
    from agentbridge.services.state_manager import StateManager

    task, runtime = prepared(database)
    assert ExecutionService(database, tmp_path / "runs").run(
        runtime, task, FakeExecutor()
    )
    with UnitOfWork(database, immediate=True) as uow:
        repo = AgentRepository(uow.connection)
        persisted = repo.get_runtime_by_run(runtime.run_id)
        StateManager(repo).transition(
            persisted,
            TaskState.VERIFYING,
            "VerificationStarted",
            "simulated_worker_crash",
        )
        persisted.updated_at = datetime.now(UTC) - timedelta(hours=1)
        repo.update_runtime(persisted)

    passed, results, _ = VerificationService(
        database, tmp_path / "runs"
    ).verify(runtime, task)

    assert passed is True
    assert results and all(result.status.value == "PASS" for result in results)
    assert runtime.state == TaskState.COMPLETED
    with database.connect() as connection:
        events = AgentRepository(connection).list_events(task.task_id)
    assert any(event.event_type == "VerificationLeaseExpired" for event in events)
