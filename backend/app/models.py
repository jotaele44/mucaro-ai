from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AskRequest(BaseModel):
    query: str = Field(min_length=1)
    top_k: int = Field(default=5, ge=1, le=20)
    retrieval_strategy: Literal["hybrid", "lexical", "vector", "bm25", "persistent", "semantic"] = "hybrid"
    model_provider: str | None = None
    model_name: str | None = None
    allow_mock_fallback: bool = False
    allow_live: bool = False
    require_offline: bool = False


class ConversationModelConfig(BaseModel):
    """The model a conversation was started with; sent back as run options on each message."""

    model_config = ConfigDict(protected_namespaces=())

    model_provider: str = Field(min_length=1, max_length=80)
    model_name: str | None = Field(default=None, max_length=200)
    allow_live: bool = False
    agent: bool = False
    vision: bool = False
    # Connectors (MCP servers, by id) whose tools this chat's model may propose. Each call still asks.
    connectors: list[str] = Field(default_factory=list, max_length=20)


class ConversationCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    model: ConversationModelConfig | None = None


class ConversationRepoRequest(BaseModel):
    """The repository a chat's model may work on. An empty repo_root clears the binding."""

    repo_root: str = Field(default="", max_length=2000)
    # Immutable image identity for container runs: name@sha256:<digest> or a local sha256:<id>.
    coding_image: str | None = Field(default=None, max_length=400)
    # owner/name on GitHub, for opening a pull request and reading CI.
    remote_repo: str | None = Field(default=None, max_length=200)


class ModelServerSettings(BaseModel):
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    # Write-only. Omit to keep the saved key; send an empty string to clear it.
    api_key: str | None = Field(default=None, max_length=2000)


class SpeechServerSettings(ModelServerSettings):
    # Sending recordings to a server that is not on this computer needs this explicit yes.
    allow_remote: bool | None = None


class ModelSettingsRequest(BaseModel):
    local: ModelServerSettings | None = None
    remote: ModelServerSettings | None = None
    speech: SpeechServerSettings | None = None


class ModelProbeRequest(BaseModel):
    base_url: str = Field(min_length=1, max_length=500)
    api_key: str | None = Field(default=None, max_length=2000)


class ModelImportRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    name: str | None = Field(default=None, max_length=250)
    replace: bool = False
    capabilities: list[str] | None = Field(default=None, max_length=8)


class ModelPullRequest(BaseModel):
    source: str = Field(min_length=1, max_length=600)
    name: str | None = Field(default=None, max_length=250)
    replace: bool = False


class ModelCopyRequest(BaseModel):
    source: str = Field(min_length=1, max_length=250)
    destination: str = Field(min_length=1, max_length=250)


class ModelApiSwitchRequest(BaseModel):
    enabled: bool
    port: int | None = Field(default=None, ge=1024, le=65535)


class ModelApiKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    scopes: list[str] | None = Field(default=None, max_length=4)


class EngineLoadRequest(BaseModel):
    model: str = Field(min_length=1, max_length=250)


class EngineUnloadRequest(BaseModel):
    model: str | None = Field(default=None, max_length=250)


class ConversationUpdateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class WorkspaceProfileRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    notes: str = Field(default="", max_length=500)


class MemoryCreateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=800)
    kind: Literal["preference", "profile", "instruction", "fact"] = "preference"
    scope: Literal["global", "workspace", "conversation"] = "global"
    scope_id: str | None = Field(default=None, max_length=160)


class MemoryUpdateRequest(BaseModel):
    enabled: bool


class PlanRequest(BaseModel):
    user_request: str = Field(min_length=1)
    inputs_available: list[str] = Field(default_factory=list)
    approval_state: str = "NOT_REQUESTED"


class WorkbenchPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_request: str = Field(min_length=1, max_length=20000)
    source_commit: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$")
    features: list[str] = Field(default_factory=list, max_length=2000)
    inputs_available: list[str] = Field(default_factory=list, max_length=2000)
    profile: Literal["blockers", "extended", "maximum"] = "maximum"
    network: Literal["isolated", "offline"] = "isolated"
    hardware: Literal["available", "unknown", "unavailable"] = "unknown"
    platforms: list[Literal["linux", "macos", "windows"]] = Field(
        default_factory=lambda: ["macos"], min_length=1, max_length=3
    )


class ApprovalRequest(BaseModel):
    gate: dict
    approved_mode: str


class DirectoryPermissionRequest(BaseModel):
    path: str = Field(min_length=1)
    reason: str | None = None


class IngestPathRequest(BaseModel):
    path: str = Field(min_length=1)


class ToolCallRequest(BaseModel):
    tool_name: str = Field(min_length=1, max_length=120)
    arguments: dict = Field(default_factory=dict)
    reason: str | None = Field(default=None, max_length=500)


class ToolDecisionRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    # When supplied, the decision binds to the exact arguments the decider saw.
    arguments_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class InteractionOptionInput(BaseModel):
    option_id: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=200)
    consequence: str | None = Field(default=None, max_length=400)


class InteractionCreateRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    options: list[InteractionOptionInput] = Field(min_length=1)
    allow_freeform: bool = True
    dismiss_pending: bool = False


class InteractionResolveRequest(BaseModel):
    expected_version: int = Field(ge=1)
    option_id: str | None = Field(default=None, max_length=80)
    freeform_text: str | None = Field(default=None, max_length=2000)


class InteractionDismissRequest(BaseModel):
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=400)


class RunOptions(BaseModel):
    top_k: int = Field(default=5, ge=1, le=20)
    retrieval_strategy: Literal["hybrid", "lexical", "vector", "bm25", "persistent", "semantic"] = "hybrid"
    model_provider: str | None = None
    model_name: str | None = None
    allow_mock_fallback: bool = False
    allow_live: bool = False
    require_offline: bool = False
    # The device reports it has no network: remote providers are refused up front instead of timing out (TGT-019).
    system_offline: bool = False
    # Let the chat's model propose tool calls; every proposal still goes through the approval gate.
    agent: bool = False
    # The chat's model can read images. Without it an attached image is not sent to the model.
    vision: bool = False
    # Connectors switched on for this chat; their tools are offered only while `agent` is on.
    connectors: list[str] = Field(default_factory=list, max_length=20)


class MessageRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20000)
    mode: Literal["plan", "ask", "auto"] = "ask"
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    interrupt: bool = False
    dismiss_pending_question: bool = False
    options: RunOptions = Field(default_factory=RunOptions)
    # Files already uploaded to this conversation that this message carries.
    attachment_ids: list[str] = Field(default_factory=list, max_length=10)


class NextVectorStartRequest(BaseModel):
    """Names a next vector the chat was shown. The prompt itself stays on the server, so extra fields are refused."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=80)
    vector_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    choice: Literal["proposed", "alt_1", "alt_2", "alt_3"] = "proposed"
    # Required: a double tap or a lost reply must never start the vector twice.
    idempotency_key: str = Field(min_length=8, max_length=128)
    options: RunOptions = Field(default_factory=RunOptions)


class ConnectorRequest(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    transport: Literal["stdio", "http"] | None = None
    command: str | list[str] | None = None
    confirm_command: bool | None = None
    url: str | None = Field(default=None, max_length=500)
    api_key: str | None = Field(default=None, max_length=2000)
    allow_remote: bool | None = None
    enabled: bool | None = None


class ScheduleCadence(BaseModel):
    kind: Literal["interval", "daily", "weekly"]
    minutes: int | None = Field(default=None, ge=1, le=10080)
    time: str | None = Field(default=None, max_length=5)
    weekday: str | None = Field(default=None, max_length=9)


class ScheduleRequest(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    prompt: str = Field(min_length=1, max_length=20000)
    mode: Literal["plan", "ask", "auto"] = "ask"
    cadence: ScheduleCadence
    options: RunOptions = Field(default_factory=RunOptions)


class ScheduleUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    prompt: str | None = Field(default=None, min_length=1, max_length=20000)
    mode: Literal["plan", "ask", "auto"] | None = None
    cadence: ScheduleCadence | None = None
    options: RunOptions | None = None
    enabled: bool | None = None


class ProjectRepo(BaseModel):
    repo_root: str = Field(default="", max_length=2000)
    remote_repo: str | None = Field(default=None, max_length=200)


class ProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    instructions: str = Field(default="", max_length=1800)
    repo: ProjectRepo | None = None


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    instructions: str | None = Field(default=None, max_length=1800)
    repo: ProjectRepo | None = None


class ProjectLinkRequest(BaseModel):
    kind: Literal["conversation", "schedule", "source"]
    id: str = Field(min_length=1, max_length=200)
    linked: bool = True


class MessageEditRequest(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    expected_revision: int = Field(default=0, ge=0)


class RunEditRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20000)
    expected_version: int = Field(ge=1)


class ExecutionEntryGateInput(BaseModel):
    gate_id: str = Field(min_length=1, max_length=120)
    state: str = Field(min_length=1, max_length=40)
    evidence_ref: str = Field(min_length=1, max_length=500)
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ExecutionEntryCreateRequest(BaseModel):
    mode: Literal["GOAL", "PLAN"]
    objective_id: str = Field(min_length=1, max_length=160)
    conversation_id: str = Field(min_length=1, max_length=160)
    prompt: str = Field(min_length=1, max_length=20000)
    runtime_mode: Literal["plan", "ask", "auto"] = "ask"
    options: dict = Field(default_factory=dict)
    source_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    required_gates: list[ExecutionEntryGateInput] = Field(min_length=1)
    policy_version: str = Field(default="execution-entry-v1", min_length=1, max_length=120)


class ExecutionEntryStateRequest(BaseModel):
    expected_version: int = Field(ge=1)
    target_state: Literal["VECTOR_READY", "PLAN_APPROVED"]


class ExecutionEntryDecisionRequest(BaseModel):
    action: Literal["Proceed", "Adjust", "Execute", "Revise"]
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=128)
    source_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    changes: dict = Field(default_factory=dict)


class ExecutionEntryResumeRequest(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=128)
