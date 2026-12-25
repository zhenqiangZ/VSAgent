"""RT5 parallel contract stubs: types, protocols and empty implementations only.

READ-ONLY SHARED INPUT for Wave 1 (S01-S07) and P10.  This module is a fixture,
not production code: it imports nothing from VSAgent and implements no stage
logic.  Field names/semantics are frozen by
``docs/autonomy/RT5-PARALLEL-CONTRACTS.md`` (contract version below).
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, TypedDict

CONTRACT_VERSION = "rt5-parallel-contracts/1.0.0"

InputKind = Literal["file", "dir", "report_dir", "registered", "unavailable"]
InputState = Literal["ready", "missing", "changed", "denied", "unsupported"]
AccessMode = Literal["read_only", "read_write"]
ResultFormat = Literal["json", "csv", "table", "log", "text"]
ResultStatus = Literal["success", "error"]
ContextStatus = Literal["active", "resolved", "superseded", "archived", "invalidated"]
MissingKind = Literal["zero", "not_applicable", "untested", "read_error", "unknown"]
CapabilityStatus = Literal["verified", "unprobed", "probe_failed", "unavailable"]


class InputObject(TypedDict):
    ref: str
    kind: InputKind
    purpose: str
    access: AccessMode
    members: list[str]
    entrypoint: str
    version: str
    readonly: bool
    state: InputState
    reason: str
    impact: str


class RuntimeStateLayers(TypedDict):
    interpreter_state: dict[str, Any]
    dependency_state: dict[str, Any]
    sandbox_state: dict[str, Any]
    input_states: dict[str, InputObject]
    workspace_state: dict[str, Any]
    execution_capabilities: dict[str, dict[str, Any]]


class EnvironmentContext(TypedDict):
    work_directory: str
    output_directory: str
    available_inputs: list[InputObject]
    runtime_identity: dict[str, Any]
    capabilities: dict[str, Any]
    dynamic_lines_version: str


class ToolResultRef(TypedDict):
    result_id: str
    session_id: str
    task_id: str
    attempt: int
    call_id: str
    version: str
    status: ResultStatus
    format: ResultFormat
    source_complete: bool
    stored: bool
    total_chars: int
    visible_chars: int
    visible_ranges: list[list[int]]
    omitted_ranges: list[list[int]]
    recoverable: bool
    expiry: str
    read_handle: str


class ContextItem(TypedDict):
    source_id: str
    version: str
    kind: str
    status: ContextStatus
    relevance: str
    recoverable: bool
    superseded_by: str | None
    reason: str


class FactRecord(TypedDict):
    fact_id: str
    source: str
    version: str
    object_key: str
    field: str
    value: Any
    unit: str
    condition: str
    missing_kind: MissingKind | None
    missing_reason: str
    display_precision: int
    result_id: str


class ResultDescription(TypedDict):
    result_id: str
    source: str
    status: str
    validation: dict[str, Any]


class DelegationScope(TypedDict):
    user_request: str
    confirmed_context: dict[str, Any]
    explicit_requirements: list[Any]
    necessary_preconditions: list[Any]
    inferred_requirements: list[Any]
    optional_extensions: list[Any]
    required_outputs: list[Any]
    constraints: list[Any]


class CostFeedbackEvent(TypedDict):
    task_id: str
    attempt: int
    step_no: int
    tool_calls: int
    context_estimate: int | None
    reusable_results: list[Any]
    repeated_read_count: int
    reason: str
    scope: str
    gap: str
    dedupe_key: str
    message_len: int


class IntegrationNote(TypedDict):
    owned_modules: list[str]
    public_interfaces: list[dict[str, Any]]
    contract_version: str
    shared_entry_hooks: list[dict[str, Any]]
    adapters: list[str]
    contract_test_file: str
    independent_test_command: str
    uncovered_e2e_scenarios: list[str]
    known_conflict_risks: list[str]


class InputStateProvider(Protocol):
    def input_objects(self) -> list[InputObject]: ...


class EnvironmentContextProvider(Protocol):
    def environment_context(self) -> EnvironmentContext: ...


class ResultStore(Protocol):
    def project(self, result_id: str) -> ToolResultRef: ...
    def read(self, result_id: str, selector: dict[str, Any]) -> dict[str, Any]: ...


class ContextLifecycle(Protocol):
    def items(self) -> list[ContextItem]: ...
    def transition(self, source_id: str, version: str, status: ContextStatus,
                   reason: str, superseded_by: str | None = None) -> ContextItem: ...


class FactValidator(Protocol):
    def validate(self, facts: list[FactRecord], delivery_text: str) -> dict[str, Any]: ...


class DelegationScopeProvider(Protocol):
    def scope(self, task_id: str, attempt: int) -> DelegationScope: ...


class CostFeedbackSink(Protocol):
    def record(self, event: CostFeedbackEvent) -> None: ...


def not_implemented(*args: Any, **kwargs: Any) -> Any:
    """Empty stub for stage implementations; P00 deliberately provides no logic."""
    raise NotImplementedError("RT5 contract stub: stage implementation required")


__all__ = [
    "CONTRACT_VERSION", "AccessMode", "CapabilityStatus", "ContextItem",
    "ContextLifecycle", "ContextStatus", "CostFeedbackEvent", "CostFeedbackSink",
    "DelegationScope", "DelegationScopeProvider", "EnvironmentContext",
    "EnvironmentContextProvider", "FactRecord", "FactValidator", "InputKind",
    "InputObject", "InputState", "InputStateProvider", "IntegrationNote",
    "MissingKind", "ResultDescription", "ResultFormat", "ResultStatus",
    "ResultStore", "RuntimeStateLayers", "ToolResultRef", "not_implemented",
]
