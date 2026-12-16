"""Pydantic schemas for studio-api requests and responses."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# --- Enums ---


class ToolStatus(str, enum.Enum):
    INSTALLED = "installed"
    RUNNING = "running"
    ERROR = "error"


class ToolType(str, enum.Enum):
    TERMINAL = "terminal"
    WEB = "web"


class WorkflowStatus(str, enum.Enum):
    PLANNING = "planning"
    PLANNED = "planned"  # planned (DAG ready) but not yet submitted
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # Taken out of the queue by the user (#687), told apart from a failure by
    # DAGMan's own files. Every status the scanner can return must be listed
    # here and in ProjectStatus: a value missing from either fails the whole
    # list response, not just the one run (#730).
    REMOVED = "removed"


class ProjectStatus(str, enum.Enum):
    DRAFT = "draft"
    GENERATED = "generated"
    PLANNED = "planned"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # A project's status is its newest submitted run's outcome
    # (workflow_scanner.project_status), so it can be "removed" too (#730).
    REMOVED = "removed"


class LLMProvider(str, enum.Enum):
    GATEWAY = "gateway"
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GOOGLE = "google"
    CUSTOM = "custom"
    OLLAMA = "ollama"


# --- Tool models ---


class ToolInfo(BaseModel):
    id: str
    name: str
    vendor: str
    description: str
    version_command: str | None = None
    install_method: str = "npm"
    install_command: str | None = None
    binary: str | None = None
    type: ToolType = ToolType.TERMINAL
    web_command: str | None = None
    supports_mcp: bool = False
    supports_web: bool = False
    required_env: list[str] = Field(default_factory=list)
    paid: bool = False  # runs on the user's own LLM subscription/API tokens
    knowledge_adapter: str | None = None
    icon: str | None = None
    homepage: str | None = None


class ToolInstallation(BaseModel):
    tool_id: str
    status: ToolStatus
    config: dict[str, Any] = Field(default_factory=dict)
    process_pid: int | None = None
    web_port: int | None = None
    installed_at: datetime
    updated_at: datetime


class ToolDetailResponse(BaseModel):
    """Tool registry info merged with installation status."""
    info: ToolInfo
    installed: bool = False
    status: ToolStatus | None = None
    process_pid: int | None = None
    web_port: int | None = None


class InstallResponse(BaseModel):
    tool_id: str
    status: str


# --- LLM models ---


class LLMConfigRequest(BaseModel):
    provider: LLMProvider
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    extra_config: dict[str, Any] = Field(default_factory=dict)


class LLMConfigResponse(BaseModel):
    provider: str
    model: str | None = None
    # Keys are write-only: GETs report presence, never the value (SEC-3) —
    # same treatment the registry password gets in /api/settings/registry.
    has_api_key: bool = False
    base_url: str | None = None
    extra_config: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = None


class ProviderInfo(BaseModel):
    id: str
    name: str
    base_url: str | None = None
    default_model: str
    api_key_env: str | None = None


class ValidateRequest(BaseModel):
    provider: str  # may be a custom-<id>; normalized server-side
    api_key: str
    base_url: str | None = None


class ValidateResponse(BaseModel):
    valid: bool
    models: list[str] = Field(default_factory=list)
    error: str | None = None


class ProviderConfigRequest(BaseModel):
    """Request to create/update a saved provider configuration."""
    provider_id: str
    name: str
    api_key: str = ""
    base_url: str = ""
    default_model: str = ""
    is_active: bool = False


class ProviderConfigResponse(BaseModel):
    provider_id: str
    name: str
    # Write-only key, as in LLMConfigResponse.
    has_api_key: bool = False
    base_url: str = ""
    default_model: str = ""
    is_active: bool = False
    updated_at: str | None = None


# --- Workflow models ---


class WorkflowRunResponse(BaseModel):
    run_id: str
    run_name: str = ""  # submit-dir name (e.g. "run0001") for display
    name: str
    run_dir: str
    status: WorkflowStatus
    total_jobs: int = 0
    completed_jobs: int = 0
    failed_jobs: int = 0
    running_jobs: int = 0  # executing on a worker
    queued_jobs: int = 0  # unfinished and not executing (queued, held, waiting)
    unfinished_jobs: int = 0  # left without a result when the run ended
    exec_site: str | None = None
    created_at: str
    updated_at: str
    # See WorkflowProjectRunResponse.
    submitted_by: str | None = None
    agent: str | None = None


class WorkflowListResponse(BaseModel):
    workflows: list[WorkflowRunResponse]


class WorkflowProjectRunResponse(BaseModel):
    run_id: str
    run_name: str = ""  # submit-dir name (e.g. "run0001") for display
    name: str
    run_dir: str
    status: str
    # Path relative to $HOME, which is JupyterLab's root — the browser only has
    # the absolute container path and cannot derive this itself.
    jupyter_path: str = ""
    # Who submitted it: "studio" (the Run button), "agent", or None when the
    # run carries no record (services/run_origin.py). `agent` names the tool.
    submitted_by: str | None = None
    agent: str | None = None


class WorkflowProjectResponse(BaseModel):
    project_id: str
    name: str
    project_dir: str
    status: ProjectStatus
    has_generator: bool = False
    has_workflow_yml: bool = False
    has_container_def: bool = False
    jupyter_path: str = ""
    runs: list[WorkflowProjectRunResponse] = Field(default_factory=list)
    # Run directories a delete would remove, including any not in ``runs``.
    runs_on_disk: int = 0


class WorkflowProjectListResponse(BaseModel):
    projects: list[WorkflowProjectResponse]


# --- File models ---


class FileEntry(BaseModel):
    name: str
    type: str  # "file" or "dir"
    size: int | None = None
    modified: str | None = None


class FileListResponse(BaseModel):
    path: str
    entries: list[FileEntry]


class FileReadResponse(BaseModel):
    path: str
    content: str
    size: int


class FileWriteRequest(BaseModel):
    path: str
    content: str


class MkdirRequest(BaseModel):
    path: str


# --- Knowledge models ---


class SkillMetadata(BaseModel):
    name: str
    description: str = ""
    slash_command: str | None = None


class SkillResponse(BaseModel):
    name: str
    content: str
    metadata: SkillMetadata


class AgentInfo(BaseModel):
    id: str
    name: str
    description: str = ""


# --- Health models ---


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
    # Pre-release qualifier ("alpha"), empty once the release is stable. The UI
    # appends it to the version in the sidebar.
    channel: str = ""


class DetailedHealthResponse(BaseModel):
    status: str = "ok"
    version: str
    db_ok: bool = False
    pegasus_version: str | None = None
    condor_version: str | None = None


# --- Settings models ---


class SettingsResponse(BaseModel):
    llm: LLMConfigResponse | None = None
    installed_tools: list[str] = Field(default_factory=list)


# --- Jupyter models ---


class JupyterStatusResponse(BaseModel):
    status: str  # "running" | "stopped" | "starting"
    port: int | None = None


# --- Notification models ---


class NotificationResponse(BaseModel):
    id: str
    kind: str  # workflow_state | job_failure | resource | manual
    severity: str = "info"  # info | success | warning | error
    title: str
    body: str | None = None
    run_id: str | None = None
    link: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    read: bool = False
    created_at: str


class NotificationListResponse(BaseModel):
    notifications: list[NotificationResponse]
    unread: int


class NotificationCreateRequest(BaseModel):
    """Raise an ad-hoc notification from another service or the UI."""

    title: str
    body: str | None = None
    kind: str = "manual"
    severity: str = "info"
    run_id: str | None = None
    link: str | None = None
    dedup_key: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class NotificationPrefs(BaseModel):
    """Muted notification categories (kinds suppressed entirely)."""

    muted: list[str] = Field(default_factory=list)
