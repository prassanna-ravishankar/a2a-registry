"""Pydantic models for API request/response validation"""

from datetime import datetime
from enum import Enum
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl, computed_field

MAX_AGENT_NAME_CHARS = 300
MAX_AGENT_DESCRIPTION_CHARS = 32_768
MAX_AGENT_AUTHOR_CHARS = 300
MAX_AGENT_VERSION_CHARS = 100
MAX_SKILLS_PER_AGENT = 200
MAX_SKILL_ID_CHARS = 200
MAX_SKILL_NAME_CHARS = 300
MAX_SKILL_DESCRIPTION_CHARS = 4_096
MAX_SKILL_TAGS = 100
MAX_SKILL_EXAMPLES = 50
MAX_MODES = 50


class Skill(BaseModel):
    """A2A Protocol Skill definition"""
    id: str = Field(max_length=MAX_SKILL_ID_CHARS)
    name: str = Field(max_length=MAX_SKILL_NAME_CHARS)
    description: str = Field(max_length=MAX_SKILL_DESCRIPTION_CHARS)
    tags: list[str] = Field(default_factory=list, max_length=MAX_SKILL_TAGS)
    examples: Optional[list[str]] = Field(default_factory=list, max_length=MAX_SKILL_EXAMPLES)
    inputModes: Optional[list[str]] = Field(default_factory=list, alias="inputModes", max_length=MAX_MODES)  # noqa: N815
    outputModes: Optional[list[str]] = Field(default_factory=list, alias="outputModes", max_length=MAX_MODES)  # noqa: N815

    model_config = {"populate_by_name": True}


class Capabilities(BaseModel):
    """A2A Protocol Capabilities"""
    streaming: bool = False
    pushNotifications: bool = Field(False, alias="pushNotifications")  # noqa: N815
    stateTransitionHistory: bool = Field(False, alias="stateTransitionHistory")  # noqa: N815
    extensions: Optional[list[dict]] = None

    model_config = {"populate_by_name": True}


class Provider(BaseModel):
    """Agent provider information"""
    organization: Optional[str] = Field(default=None, max_length=MAX_AGENT_AUTHOR_CHARS)
    url: Optional[HttpUrl] = None


class AgentBase(BaseModel):
    """Base agent model with A2A Protocol fields"""
    protocolVersion: str = Field(alias="protocolVersion", max_length=MAX_AGENT_VERSION_CHARS)  # noqa: N815
    name: str = Field(max_length=MAX_AGENT_NAME_CHARS)
    description: str = Field(max_length=MAX_AGENT_DESCRIPTION_CHARS)
    author: str = Field(max_length=MAX_AGENT_AUTHOR_CHARS)
    wellKnownURI: HttpUrl = Field(alias="wellKnownURI")  # noqa: N815
    url: HttpUrl
    version: str = Field(max_length=MAX_AGENT_VERSION_CHARS)

    provider: Optional[Provider] = None
    documentationUrl: Optional[HttpUrl] = Field(None, alias="documentationUrl")  # noqa: N815
    iconUrl: Optional[HttpUrl] = Field(None, alias="iconUrl")  # noqa: N815
    supportsAuthenticatedExtendedCard: Optional[bool] = Field(None, alias="supportsAuthenticatedExtendedCard")  # noqa: N815
    security: Optional[list[dict]] = None
    securitySchemes: Optional[dict] = Field(None, alias="securitySchemes")  # noqa: N815

    capabilities: Capabilities
    defaultInputModes: list[str] = Field(alias="defaultInputModes", max_length=MAX_MODES)  # noqa: N815
    defaultOutputModes: list[str] = Field(alias="defaultOutputModes", max_length=MAX_MODES)  # noqa: N815
    skills: list[Skill] = Field(max_length=MAX_SKILLS_PER_AGENT)

    # Conformance flag (NULL/True = standard, False = non-standard)
    conformance: Optional[bool] = None
    conformance_errors: Optional[list[str]] = None

    # Optional registry extensions
    homepage: Optional[HttpUrl] = None
    repository: Optional[HttpUrl] = None
    license: Optional[str] = None
    pricing: Optional[str] = None
    contact: Optional[str] = None

    model_config = {"populate_by_name": True}


class AgentCreate(AgentBase):
    """Model for creating a new agent (POST /agents) - full payload"""
    pass


class AgentRegister(BaseModel):
    """Simplified registration - just provide the wellKnownURI"""
    wellKnownURI: HttpUrl = Field(alias="wellKnownURI")  # noqa: N815

    # Optional overrides (if not in agent card)
    author: Optional[str] = Field(default=None, max_length=MAX_AGENT_AUTHOR_CHARS)

    model_config = {"populate_by_name": True}


class AgentInDB(AgentBase):
    """Agent model as stored in database (includes metadata)"""
    id: UUID
    created_at: datetime
    updated_at: datetime
    hidden: bool = False
    flag_count: int = 0
    maintainer_notes: Optional[str] = None
    # Assigned by Jev from app.categories; not part of the Agent Card.
    category: Optional[str] = None
    category_secondary: Optional[str] = None


class TaskConformance(BaseModel):
    """
    Result of the most recent A2A `message/send` probe.

    Separate from `conformance` (which validates the agent card schema).
    Lets clients distinguish "card looks right" from "endpoint actually works".
    """
    category: str
    passed: bool
    checked_at: datetime
    response_ms: Optional[int] = None


class AgentPublic(AgentInDB):
    """Public agent model with computed health metrics"""
    uptime_percentage: Optional[float] = None
    avg_response_time_ms: Optional[int] = None
    last_health_check: Optional[datetime] = None
    is_healthy: Optional[bool] = None
    status_notes: list[str] = Field(default_factory=list)
    task_conformance: Optional[TaskConformance] = None

    @computed_field
    @property
    def transport(self) -> Literal["https", "http"]:
        """"https" only when both the card and the endpoint it names use HTTPS.
        The registry never chats with or probes an "http" listing."""
        secure = self.wellKnownURI.scheme == "https" and self.url.scheme == "https"
        return "https" if secure else "http"


class HealthCheck(BaseModel):
    """Health check record"""
    id: int
    agent_id: UUID
    checked_at: datetime
    status_code: Optional[int] = None
    response_time_ms: Optional[int] = None
    success: bool
    error_message: Optional[str] = None


class HealthStatus(BaseModel):
    """Current health status for an agent"""
    agent_id: UUID
    is_healthy: bool
    uptime_percentage: float
    avg_response_time_ms: int
    last_check: datetime
    total_checks: int
    successful_checks: int


class UptimeMetrics(BaseModel):
    """Historical uptime metrics for an agent"""
    agent_id: UUID
    period_days: int = 30
    uptime_percentage: float
    avg_response_time_ms: int
    total_checks: int
    successful_checks: int
    failed_checks: int
    last_check: datetime
    history: list[HealthCheck] = Field(default_factory=list)


class RegistryStats(BaseModel):
    """Registry-wide statistics"""
    total_agents: int
    healthy_agents: int
    health_percentage: float
    new_agents_this_week: int
    new_agents_this_month: int
    total_skills: int
    trending_skills: list[dict[str, Any]] = Field(default_factory=list)
    avg_response_time_ms: int
    generated_at: datetime


class FlagReason(str, Enum):
    spam = "spam"
    harmful = "harmful"
    impersonation = "impersonation"
    other = "other"


class AgentFlag(BaseModel):
    """Community flag/report"""
    agent_id: UUID
    reason: FlagReason = FlagReason.other
    details: Optional[str] = None


class AgentFlagInDB(AgentFlag):
    """Flag record in database"""
    id: int
    flagged_at: datetime
    ip_address: Optional[str] = None
    agent_name: Optional[str] = None


class CategoryInfo(BaseModel):
    """One registry category, as defined in app.categories."""
    slug: str
    label: str
    description: str
    agent_count: int


class UptimePoint(BaseModel):
    """One health check, reduced to what the agent page charts."""
    checked_at: datetime
    success: bool


class UptimeSummary(BaseModel):
    """An agent's uptime as GET /agents/{id}/uptime reports it, with history trimmed to UptimePoint."""
    period_days: int
    uptime_percentage: float
    avg_response_time_ms: int
    total_checks: int
    successful_checks: int
    failed_checks: int
    last_check: datetime
    history: list[UptimePoint] = Field(default_factory=list)


class RegistrySnapshot(BaseModel):
    """Everything the static site build reads, in one response."""
    generated_at: datetime
    total: int
    agents: list[AgentPublic]
    uptime: dict[UUID, UptimeSummary]
    stats: RegistryStats
    categories: list[CategoryInfo]


# "ranked" puts verified, reliable agents first, but its keys (maintainer note,
# 24h uptime) change between requests, so an offset walk can repeat or skip rows.
# "created" orders by keys that never change and appends new agents at the end:
# use it to walk every page.
AgentSort = Literal["ranked", "created"]


class PaginatedAgents(BaseModel):
    """Paginated list of agents"""
    agents: list[AgentPublic]
    total: int
    limit: int
    offset: int
    sort: AgentSort = "ranked"
