class AgentBridgeError(Exception):
    """Base package error."""


class InvalidTransitionError(AgentBridgeError):
    """Raised when a state transition is not allowed."""


class ExecutorUnavailableError(AgentBridgeError):
    """Raised when an executor binary is unavailable."""


class ExecutorPolicyError(AgentBridgeError):
    """Raised when an executor cannot faithfully enforce the task policy."""


class TaskNotFoundError(AgentBridgeError):
    """Raised when a task or run cannot be found."""


class ConcurrentUpdateError(AgentBridgeError):
    """Raised when a stale runtime tries to overwrite a newer revision."""



class ExecutionAlreadyClaimedError(AgentBridgeError):
    """Raised when another process already owns the task execution phase."""



class VerificationAlreadyClaimedError(AgentBridgeError):
    """Raised when another process owns a live verification attempt."""
