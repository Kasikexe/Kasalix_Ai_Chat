"""Session Log — append-only event stream for Koding agent runs.

Every token the model sees is recorded. This is the source of truth for
trajectory view, resume, fork, and audit. Follows DeepSeek Harness's
principle: "Model-visible means recorded."
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import get_data_dir
from ..logger import error as log_error
from ..models import Conversation, Message, ToolActivity

SESSION_EVENT_TYPES = (
    "run:start",
    "run:end",
    "turn:start",
    "turn:end",
    "message",
    "tool:call",
    "tool:result",
    "plan",
    "plan:update",
    "verify",
    "thinking",
    "error",
    "stage",
)


def tool_argument_summary(tool: str, args: dict[str, Any]) -> str:
    def field(key: str) -> str:
        value = args.get(key)
        return value[:250] if isinstance(value, str) else ""

    if tool == "rename_file":
        return " → ".join(filter(None, (field("from"), field("to"))))
    if tool == "browser":
        return " ".join(filter(None, (field("operation"), field("path") or field("url") or field("selector"))))
    if tool == "run_command":
        return field("command") or " ".join(filter(None, (field("operation"), field("process_id"))))
    if tool == "create_work_file":
        return field("title")
    if tool in ("inspect_work_file", "edit_work_file"):
        return field("sheet") or field("fileName")
    return field("path") or field("pattern") or field("query")


def finish_tool_activity(timeline: list[ToolActivity], tool: str | None, ok: bool) -> None:
    for event in reversed(timeline):
        if event["tool"] == tool and event["status"] == "running":
            event["status"] = "done" if ok else "error"
            break


def _saved_tool_activity(path: Path, reply_at: float) -> list[ToolActivity]:
    timeline: list[ToolActivity] = []
    with path.open(encoding="utf-8") as log:
        for line in log:
            event = json.loads(line)
            if event.get("type") == "run:end":
                ended = datetime.fromisoformat(event["ts"]).timestamp() * 1000
                if ended <= reply_at:
                    return [{**step, "status": "error" if step["status"] == "running" else step["status"]} for step in timeline]
                break
            if event.get("type") == "tool:call":
                call = json.loads(event["content"])
                tool, args = call.get("tool"), call.get("args")
                if isinstance(tool, str) and isinstance(args, dict):
                    timeline.append({"type": "tool", "tool": tool, "args": tool_argument_summary(tool, args), "status": "running"})
            elif event.get("type") == "tool:result":
                finish_tool_activity(timeline, event.get("label"), bool((event.get("meta") or {}).get("ok")))
    return []


def restore_tool_history(conversations: dict[str, Conversation]) -> bool:
    """Match legacy replies to completed logs by owner, session and turn timestamps."""
    candidates: dict[tuple[str, str], list[tuple[float, float, Message]]] = {}
    for conv in conversations.values():
        if conv.get("mode") != "agent" or not conv.get("ownerId"):
            continue
        last_user = None
        for message in conv.get("messages", []):
            if not isinstance(message, dict):
                continue
            if message.get("role") == "user":
                last_user = message.get("timestamp")
            elif message.get("role") == "assistant":
                reply_at = message.get("timestamp")
                if "timeline" not in message and isinstance(last_user, (int, float)) and isinstance(reply_at, (int, float)):
                    candidates.setdefault((conv["ownerId"], conv["id"]), []).append((last_user, reply_at, message))
                last_user = None
    if not candidates:
        return False

    matches: dict[int, list[Path]] = {}
    for path in (get_data_dir() / "session-logs").glob("*.jsonl"):
        try:
            with path.open(encoding="utf-8") as log:
                first = json.loads(log.readline())
            meta = first["meta"]
            turns = candidates.get((meta.get("ownerId"), meta.get("conversationId")))
            if first.get("type") != "run:start" or not turns:
                continue
            started = datetime.fromisoformat(first["ts"]).timestamp() * 1000
            for user_at, reply_at, message in turns:
                if user_at <= started <= reply_at:
                    matches.setdefault(id(message), []).append(path)
                    break
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue

    for turns in candidates.values():
        for _, reply_at, message in turns:
            paths = matches.get(id(message), [])
            message["timeline"] = []
            if len(paths) == 1:
                try:
                    message["timeline"] = _saved_tool_activity(paths[0], reply_at)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    pass
    return True


class SessionLog:
    """Append-only JSONL writer for a single agent run."""

    def __init__(self, run_id: str | None = None, owner_id: str | None = None, conversation_id: str | None = None) -> None:
        import random

        self.run_id = run_id or f"run-{int(time.time() * 1000)}-{''.join(random.choices('abcdefghijklmnopqrstuvwxyz0123456789', k=6))}"
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.owner_id = owner_id
        self.conversation_id = conversation_id
        self.seq = 0
        data_dir = get_data_dir()
        self.file_path = str(Path(data_dir) / "session-logs" / f"{self.run_id}.jsonl")

    async def init(self) -> None:
        """Initialize the log file and write run:start event."""
        try:
            os.makedirs(os.path.dirname(self.file_path), exist_ok=True)
            await self.append({"ts": self.started_at, "type": "run:start", "meta": {"runId": self.run_id, "ownerId": self.owner_id, "conversationId": self.conversation_id}})
        except Exception as e:  # noqa: BLE001
            log_error(f"[session-log] Failed to init: {e}")

    async def append(self, event: dict[str, Any]) -> None:
        """Append an event to the log file. Fire-and-forget — never blocks the pipeline."""
        self.seq += 1
        full = {**event, "seq": self.seq}
        try:
            with open(self.file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(full, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001
            log_error(f"[session-log] Failed to append: {e}")

    async def log_message(self, role: str, content: str, meta_visible: bool = True) -> None:
        """Record a message the model saw (or will see)."""
        truncated = content[:50_000] + "\n...[truncated in log]" if len(content) > 50_000 else content
        await self.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "type": "message",
                "role": role,
                "content": truncated,
                "modelVisible": meta_visible,
            }
        )

    async def log_tool_call(self, tool: str, args: dict[str, Any]) -> None:
        """Record a tool call the model made."""
        await self.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "type": "tool:call",
                "label": tool,
                "content": json.dumps({"tool": tool, "args": args}, ensure_ascii=False),
            }
        )

    async def log_tool_result(self, tool: str, output: str, ok: bool) -> None:
        """Record a tool result fed back to the model."""
        truncated = output[:20_000] + "\n...[truncated in log]" if len(output) > 20_000 else output
        await self.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "type": "tool:result",
                "label": tool,
                "content": truncated,
                "meta": {"ok": ok},
            }
        )

    async def log_plan(self, plan: str, meta: dict[str, Any] | None = None) -> None:
        """Record a plan the model created."""
        await self.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "type": "plan",
                "content": plan,
                "meta": meta,
            }
        )

    async def log_plan_update(self, update: str, meta: dict[str, Any] | None = None) -> None:
        """Record a plan update (step completed, step added)."""
        await self.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "type": "plan:update",
                "content": update,
                "meta": meta,
            }
        )

    async def log_verify(self, command: str, output: str, passed: bool) -> None:
        """Record a verification run."""
        truncated = output[:5_000] + "\n...[truncated]" if len(output) > 5_000 else output
        await self.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "type": "verify",
                "label": command,
                "content": truncated,
                "meta": {"passed": passed},
            }
        )

    async def log_stage(self, stage: str) -> None:
        """Record a stage change."""
        await self.append(
            {"ts": datetime.now(timezone.utc).isoformat(), "type": "stage", "label": stage}
        )

    async def end(self) -> None:
        """Record the end of a run."""
        await self.append(
            {"ts": datetime.now(timezone.utc).isoformat(), "type": "run:end", "meta": {"runId": self.run_id}}
        )

    async def read_all(self) -> list[dict[str, Any]]:
        """Read all events from the log file."""
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                lines = [ln for ln in f.read().split("\n") if ln.strip()]
            return [json.loads(ln) for ln in lines]
        except OSError:
            return []

    async def rebuild_history(self) -> list[dict[str, str]]:
        """Reconstruct the model-visible history from the log."""
        messages: list[dict[str, str]] = []
        for e in await self.read_all():
            if e.get("type") == "message" and e.get("role") and e.get("content"):
                messages.append({"role": e["role"], "content": e["content"]})
        return messages

    def get_run_id(self) -> str:
        return self.run_id

    def get_file_path(self) -> str:
        return self.file_path


async def list_session_logs(owner_id: str | None = None) -> list[dict[str, str]]:
    """List all session log files, sorted by most recent first."""
    try:
        log_dir = Path(get_data_dir()) / "session-logs"
        if not log_dir.is_dir():
            return []
        logs: list[dict[str, str]] = []
        for f in log_dir.iterdir():
            if not f.name.endswith(".jsonl"):
                continue
            if owner_id is not None:
                try:
                    with f.open("r", encoding="utf-8") as stream:
                        first = json.loads(stream.readline())
                    if first.get("meta", {}).get("ownerId") != owner_id:
                        continue
                except (OSError, ValueError, AttributeError):
                    continue
            logs.append(
                {
                    "runId": f.name[: -len(".jsonl")],
                    "filePath": str(f),
                    "mtime": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat(),
                }
            )
        return sorted(logs, key=lambda x: x["mtime"], reverse=True)
    except OSError:
        return []


async def read_session_log(run_id: str) -> list[dict[str, Any]]:
    """Read a specific session log by run ID."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        return []
    file_path = Path(get_data_dir()) / "session-logs" / f"{run_id}.jsonl"
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().split("\n") if ln.strip()]
        return [json.loads(ln) for ln in lines]
    except OSError:
        return []
