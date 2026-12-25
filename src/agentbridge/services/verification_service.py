from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from agentbridge.domain.enums import (
    ArtifactType,
    ClaimLevel,
    FailureCategory,
    TaskState,
    VerificationStatus,
)
from agentbridge.domain.runtime import TaskRuntime
from agentbridge.domain.task import TaskEnvelope
from agentbridge.domain.verification import ClaimReport, VerificationResult
from agentbridge.errors import VerificationAlreadyClaimedError
from agentbridge.interpreters.artifact_collector import artifact_for
from agentbridge.persistence.database import Database
from agentbridge.persistence.repository import AgentRepository
from agentbridge.persistence.unit_of_work import UnitOfWork
from agentbridge.services.state_manager import StateManager
from agentbridge.verification.base import Verifier
from agentbridge.verification.command_verifier import CommandVerifier
from agentbridge.verification.file_verifier import FileExistsVerifier
from agentbridge.verification.git_verifier import GitDiffVerifier


class VerificationService:
    def __init__(self, database: Database, runs_dir: Path) -> None:
        self.database = database
        self.runs_dir = Path(runs_dir)
        self.verifiers: dict[str, Verifier] = {
            "gitdiff": GitDiffVerifier(),
            "fileexists": FileExistsVerifier(),
        }

    def verify(
        self, runtime: TaskRuntime, envelope: TaskEnvelope
    ) -> tuple[bool, list[VerificationResult], ClaimReport]:
        run_dir = self.runs_dir / runtime.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        verification_dir = (
            run_dir / "verifications" / f"verification-{uuid4().hex.upper()}"
        )
        command_verifier = CommandVerifier(
            timeout_seconds=envelope.budget.timeout_seconds,
            evidence_dir=verification_dir,
        )
        verifiers = {**self.verifiers, "command": command_verifier}

        # Claim the verification phase in a short transaction. External test
        # processes must never run while a SQLite write transaction is open.
        lease_seconds = max(60, envelope.budget.timeout_seconds + 60)
        with UnitOfWork(self.database, immediate=True) as uow:
            repo = AgentRepository(uow.connection)
            persisted = repo.get_runtime_by_run(runtime.run_id)
            manager = StateManager(repo)
            if persisted.state == TaskState.VERIFYING:
                updated_at = persisted.updated_at
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=UTC)
                age_seconds = (datetime.now(UTC) - updated_at).total_seconds()
                if age_seconds <= lease_seconds:
                    raise VerificationAlreadyClaimedError(
                        "A live verification claim already owns this run"
                    )
                manager.transition(
                    persisted,
                    TaskState.WAITING_VERIFICATION,
                    "VerificationLeaseExpired",
                    "stale_verification_claim_reclaimed",
                    extra={"age_seconds": round(age_seconds, 2)},
                )
            if persisted.state != TaskState.WAITING_VERIFICATION:
                raise ValueError(
                    "Verification requires WAITING_VERIFICATION, "
                    f"found {persisted.state.value}"
                )
            claim_event = manager.transition(
                persisted,
                TaskState.VERIFYING,
                "VerificationStarted",
                "checks_dispatched",
                extra={"lease_seconds": lease_seconds},
            )
            verification_claim_id = claim_event.event_id
            artifacts = repo.list_artifacts(runtime.run_id)
        self._sync_runtime(runtime, persisted)

        workspace = Path(envelope.target.workspace).resolve()
        results: list[VerificationResult] = []
        new_artifacts = []
        for item in envelope.acceptance:
            verifier = verifiers.get(item.type)
            if verifier is None:
                results.append(
                    VerificationResult(
                        check_id=item.id,
                        status=VerificationStatus.UNKNOWN,
                        verifier_id="unsupported",
                        failure_category=FailureCategory.INPUT,
                        detail=f"No verifier for acceptance type {item.type}",
                    )
                )
                continue
            try:
                result = verifier.check(
                    item, artifacts, run_dir, workspace, envelope.permissions
                )
            except Exception as exc:  # noqa: BLE001 - verifier boundary is fail-closed
                result = VerificationResult(
                    check_id=item.id,
                    status=VerificationStatus.UNKNOWN,
                    verifier_id=verifier.verifier_id,
                    failure_category=FailureCategory.TOOL,
                    detail=f"{type(exc).__name__}: {str(exc)[:500]}",
                )
            if item.type == "command":
                log_path = command_verifier.log_path(run_dir, item.id)
                if log_path.exists():
                    evidence = artifact_for(
                        runtime.task_id,
                        runtime.run_id,
                        log_path,
                        ArtifactType.LOG,
                        result.verifier_id,
                        run_dir,
                    )
                    new_artifacts.append(evidence)
                    artifacts.append(evidence)
                    result = result.model_copy(
                        update={"artifact_id": evidence.artifact_id}
                    )
            results.append(result)
            self._heartbeat(runtime, verification_claim_id)

        passed = bool(results) and all(
            result.status == VerificationStatus.PASS for result in results
        )
        report = ClaimReport(
            allowed_claims=["All declared acceptance checks passed"] if passed else [],
            forbidden_claims=[
                "The implementation is universally correct",
                "No undiscovered defects exist",
                "External effectiveness has been established",
            ],
            max_claim_level=ClaimLevel.EXECUTED if passed else ClaimLevel.GENERATED,
        )

        # Persist results and the terminal transition only after all external
        # commands have exited. Re-read the row to reject stale concurrent work.
        with UnitOfWork(self.database) as uow:
            repo = AgentRepository(uow.connection)
            persisted = repo.get_runtime_by_run(runtime.run_id)
            if (
                persisted.state != TaskState.VERIFYING
                or persisted.latest_event_id != verification_claim_id
            ):
                raise VerificationAlreadyClaimedError(
                    "Verification claim was superseded before results could be committed"
                )
            repo.save_artifacts(new_artifacts)
            repo.save_verification_results(runtime.run_id, results)
            manager = StateManager(repo)
            if passed:
                manager.transition(
                    persisted,
                    TaskState.COMPLETED,
                    "VerificationPassed",
                    "all_acceptance_checks_passed",
                    extra={"claim_level": report.max_claim_level.value},
                )
            else:
                manager.transition(
                    persisted,
                    TaskState.ACCEPTANCE_FAILED,
                    "VerificationFailed",
                    "one_or_more_checks_failed",
                    extra={
                        "failed_checks": [
                            result.check_id
                            for result in results
                            if result.status != VerificationStatus.PASS
                        ]
                    },
                )
                manager.transition(
                    persisted,
                    TaskState.REPAIR_READY,
                    "RepairReady",
                    "acceptance_failure",
                )
        self._sync_runtime(runtime, persisted)
        return passed, results, report

    def _heartbeat(self, runtime: TaskRuntime, claim_id: str) -> None:
        with UnitOfWork(self.database, immediate=True) as uow:
            repo = AgentRepository(uow.connection)
            persisted = repo.get_runtime_by_run(runtime.run_id)
            if (
                persisted.state != TaskState.VERIFYING
                or persisted.latest_event_id != claim_id
            ):
                raise VerificationAlreadyClaimedError(
                    "Verification claim was superseded while checks were running"
                )
            persisted.updated_at = datetime.now(UTC)
            repo.update_runtime(persisted)
        self._sync_runtime(runtime, persisted)

    @staticmethod
    def _sync_runtime(target: TaskRuntime, source: TaskRuntime) -> None:
        for field in TaskRuntime.model_fields:
            setattr(target, field, getattr(source, field))
