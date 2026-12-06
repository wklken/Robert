"""Stable execution values; member values are existing storage and protocol strings."""

from enum import StrEnum, unique


@unique
class AttemptStatus(StrEnum):
    PREPARED = "prepared"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STALE = "stale"
    CANCELED = "canceled"


@unique
class RoundStatus(StrEnum):
    QUEUED = "queued"
    PREPARING = "preparing"
    REVIEWING = "reviewing"
    VOTING = "voting"
    SYNTHESIZING = "synthesizing"
    READY = "ready"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELED = "canceled"
    SUPERSEDED = "superseded"
    ATTENTION = "attention"
    WAITING_FOR_USER = "waiting_for_user"


@unique
class ReviewReportMode(StrEnum):
    MODEL_SYNTHESIS = "model_synthesis"
    DETERMINISTIC_V1 = "deterministic_v1"


@unique
class ModelRunStatus(StrEnum):
    PREPARED = "prepared"
    WAITING = "waiting"
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    ABANDONED = "abandoned"
    SUPERSEDED = "superseded"


@unique
class BindingStatus(StrEnum):
    ACTIVE = "active"
    TERMINAL = "terminal"
    ATTENTION = "attention"


@unique
class WorkerPhase(StrEnum):
    PREPARE = "prepare"
    ANALYZE = "analyze"
    PLAN = "plan"
    EXECUTE = "execute"
    VERIFY = "verify"
    PUBLISH = "publish"
    HANDOFF = "handoff"


RUNNING_ATTEMPT_STATUSES = frozenset(
    {
        AttemptStatus.RUNNING.value,
        AttemptStatus.STALE.value,
    }
)


@unique
class ModelCommandStatus(StrEnum):
    READ = "read"
    EXITED = "exited"
    TIMED_OUT = "timed_out"
    STOPPED = "stopped"
    INVALID_OUTPUT = "invalid_output"
    LAUNCH_FAILED = "launch_failed"
    PROCESS_ATTENTION = "process_attention"


CONTROLLER_FAILURE_STATUS = "failed_robert_controller"
NATIVE_REVIEW_CONTROLLERS = frozenset(
    {
        "robert_agent.workflows.review.coordinator",
        "robert_agent.workflows.pre_pr_review.coordinator",
        "robert_agent.delivery.application.review_publication",
    }
)


# Recovery metadata for a stopped attempt; the attempt itself remains FAILED.
MODEL_DECISION_WAIT_STATUS = "waiting_for_model_decision"
