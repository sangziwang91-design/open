from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from agentbridge.domain.enums import TaskState
from agentbridge.errors import ExecutionAlreadyClaimedError
from agentbridge.executors.fake import FakeExecutor
from agentbridge.persistence.repository import AgentRepository
from agentbridge.services.execution_service import ExecutionService
from tests.test_execution_service import prepared


def test_two_processes_cannot_claim_or_recover_the_same_ready_task(
    database, tmp_path: Path
) -> None:
    task, runtime = prepared(database)
    stale_runtime = runtime.model_copy(deep=True)
    entered_prepare = Event()
    release_prepare = Event()

    class BlockingFakeExecutor(FakeExecutor):
        def prepare(self, envelope, run_dir):
            entered_prepare.set()
            if not release_prepare.wait(timeout=10):
                raise TimeoutError("test did not release first executor")
            return super().prepare(envelope, run_dir)

    first_executor = BlockingFakeExecutor()
    service = ExecutionService(database, tmp_path / "runs")
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(service.run, runtime, task, first_executor)
        try:
            assert entered_prepare.wait(timeout=5)
            with pytest.raises(ExecutionAlreadyClaimedError):
                ExecutionService(database, tmp_path / "runs").run(
                    stale_runtime, task, FakeExecutor()
                )
        finally:
            release_prepare.set()
        assert first.result(timeout=10) is True

    with database.connect() as connection:
        repo = AgentRepository(connection)
        persisted = repo.get_runtime_by_run(runtime.run_id)
        attempts = connection.execute(
            "SELECT COUNT(*) FROM execution_attempts WHERE run_id=?",
            (runtime.run_id,),
        ).fetchone()[0]
        events = repo.list_events(task.task_id)

    assert persisted.state == TaskState.WAITING_VERIFICATION
    assert persisted.attempt_count == 1
    assert attempts == 1
    assert not any(event.event_type == "ForcedRecovery" for event in events)
