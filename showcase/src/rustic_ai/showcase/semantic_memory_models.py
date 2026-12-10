"""Public outcomes and bounds for the Semantic Memory Assistant."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rustic_ai.core.guild.dsl import BaseAgentProps
from rustic_ai.uniko_agent import DocumentSourceOutcome


class SemanticMemoryAssistantConfig(BaseAgentProps):
    assistant_agent_id: str = "memory_assistant"
    scraper_agent_id: str = "playwright_agent"
    document_coordinator_id: str = "document_coordinator"
    deadline_seconds: float = Field(default=600, gt=0, le=3600)
    commit_timeout_seconds: float = Field(default=15, gt=0, le=60)
    max_active_requests: int = Field(default=32, ge=1, le=128)
    completed_request_limit: int = Field(default=1024, ge=1, le=4096)
    max_source_bytes: int = Field(default=16 * 1024 * 1024, ge=1, le=128 * 1024 * 1024)
    max_workflow_bytes: int = Field(default=32 * 1024 * 1024, ge=1, le=128 * 1024 * 1024)
    max_message_characters: int = Field(default=12000, ge=1, le=16000)
    """The longest message text accepted; longer text belongs in a file."""
    recent_turns_max_characters: int = Field(default=32000, ge=0, le=128000)
    """Each user's recent turns sent with every request, newest whole; 0 sends none."""
    evidence_max_characters: int = Field(default=6000, ge=1, le=32000)
    """Characters of document evidence rendered per model call, split between a round's pages."""
    evidence_token_budget: int = Field(default=2000, ge=1, le=10000)
    """Tokens of document evidence rendered per model call, split between a round's pages."""


class SemanticMemoryAssistantResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    answer: str
    memory_status: Literal["saved", "unconfirmed", "not_requested"]
    warning: str | None = None
    sources: list[DocumentSourceOutcome] = Field(default_factory=list, max_length=32)


class SemanticMemoryAssistantError(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str
    error: str
    message: str
    status_code: int | None = None
    """The model call's status, for `model_call_failed`."""
    provider_code: str | None = Field(default=None, max_length=64)
    """The provider's own error code, such as `insufficient_quota`, for `model_call_failed`."""
    category: str | None = Field(default=None, max_length=64)
    """A fixed failure category raised before the provider was called, such as `workflow_timed_out`."""
    sources: list[DocumentSourceOutcome] = Field(default_factory=list, max_length=32)
