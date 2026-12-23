"""Shared types — mirrors backend/src/types.ts.

The TS backend works with loose JSON objects end-to-end; the Python port keeps
the same shapes as plain dicts (with TypedDicts for documentation and a few
constructors) so the API payload stays byte-compatible.
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

Role = Literal["user", "assistant", "system"]
ConversationMode = Literal["chat", "agent", "work"]


class ContextUsage(TypedDict):
    usedTokens: int
    limitTokens: int
    promptTokens: int
    generatedTokens: int


class PromptCache(TypedDict):
    cachedTokens: int
    uncachedTokens: int
    hitRate: float


class EngineUsage(TypedDict):
    contextUsage: ContextUsage
    promptCache: NotRequired[PromptCache]
    sessionPromptCache: NotRequired[PromptCache]


class ToolActivity(TypedDict):
    type: Literal["tool"]
    tool: str
    args: str
    status: Literal["running", "done", "error"]


class WorkFile(TypedDict):
    id: str
    name: str
    format: Literal["docx", "pptx", "xlsx"]
    source: Literal["upload", "created", "revised"]
    parentId: str | None
    size: int
    createdAt: int


class Message(TypedDict, total=False):
    role: Role
    content: str
    timestamp: float
    thinking: str  # reasoning text from qwen3/deepseek-r1 style models
    # Pages a web search actually used for this reply ({title, url}), shown by
    # the clients as source links under the answer.
    sources: list[dict[str, str]]
    engineUsage: EngineUsage
    timeline: list[ToolActivity]
    durationMs: int
    tokensPerSecond: float
    evalCount: int
    generatedBy: str
    modelSource: str
    workFiles: list[WorkFile]


class AgentResumeState(TypedDict, total=False):
    history: list[dict[str, str]]
    pendingPlan: str


class RemoteKodingRun(TypedDict, total=False):
    status: str
    startedAt: int
    finishedAt: int
    error: str


class Conversation(TypedDict, total=False):
    id: str
    title: str
    messages: list[Message]
    model: str
    mode: ConversationMode
    pluginModeId: str
    pluginSelection: dict[str, str]
    workspacePath: str | None
    agentState: AgentResumeState | None
    remoteRuns: dict[str, RemoteKodingRun]
    sessionPromptCache: PromptCache
    ownerId: str
    createdAt: float
    updatedAt: float


class OllamaModel(TypedDict, total=False):
    name: str
    size: float
    modified_at: str
    digest: str
    supportsThinking: bool
    details: dict[str, Any]


class ToolLoopMessage(TypedDict, total=False):
    """A message inside the model-driven tool-calling loop (transient)."""

    role: str
    content: str
    tool_calls: list[dict[str, Any]]


def make_message(role: Role, content: str, **extra: Any) -> Message:
    msg: Message = {"role": role, "content": content}
    msg.update(extra)  # type: ignore[typeddict-item]
    return msg
