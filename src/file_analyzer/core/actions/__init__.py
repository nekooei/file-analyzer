"""Action plans, journaled execution, and undo."""

from file_analyzer.core.actions.errors import (
    ActionsError,
    GuardrailError,
    JournalError,
    PlanError,
    RecycleError,
    UndoError,
    VerifyError,
)
from file_analyzer.core.actions.executor import CancelToken, ExecuteResult, Progress, execute
from file_analyzer.core.actions.journal import (
    ACTIONS_SCHEMA_SQL,
    PlanSummary,
    RecoveryReport,
    ensure_schema,
    list_plans,
    recover,
)
from file_analyzer.core.actions.models import (
    ActionPlan,
    KeepLocation,
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    OthersDisposition,
    PlannedOp,
)
from file_analyzer.core.actions.plan import (
    build_merge_plan,
    dry_run,
    plan_from_json,
    plan_to_csv,
    plan_to_json,
)
from file_analyzer.core.actions.preflight import ExecutionRefused, PreflightResult, preflight
from file_analyzer.core.actions.undo import UndoResult, undo_op, undo_plan

__all__ = [
    "ACTIONS_SCHEMA_SQL",
    "ActionPlan",
    "ActionsError",
    "CancelToken",
    "ExecuteResult",
    "ExecutionRefused",
    "GuardrailError",
    "JournalError",
    "KeepLocation",
    "Member",
    "MergeGroup",
    "MergeOptions",
    "OpType",
    "OthersDisposition",
    "PlanError",
    "PlanSummary",
    "PlannedOp",
    "PreflightResult",
    "Progress",
    "RecoveryReport",
    "RecycleError",
    "UndoError",
    "UndoResult",
    "VerifyError",
    "build_merge_plan",
    "dry_run",
    "ensure_schema",
    "execute",
    "list_plans",
    "plan_from_json",
    "plan_to_csv",
    "plan_to_json",
    "preflight",
    "recover",
    "undo_op",
    "undo_plan",
]
