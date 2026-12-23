"""Chat routes — mirrors backend/src/routes/chat.ts (SSE streaming)."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import os
import re
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..agent import get_background_processes, resolve_pending_approval, resolve_pending_question, resolve_browser_action, close_conversation_resources, resolve_workspace_root
from ..attachments import persist_data_urls, strip_image_markers
from ..deps import user_id_from_request
from ..extractor import extract_memory_from_turn
from ..logger import error as log_error, info as log_info
from ..memory import get_memory, update_memory, plugin_memory_id
from ..model_assignments import get_model_assignment, get_resolved_model
from ..ollama_client import StreamOptions, chat as ollama_chat
from ..pipeline import run_pipeline
from ..settings_store import get_cloud_settings
from ..storage import add_message, create_conversation, get_conversation, update_conversation
from ..models import EngineUsage, PromptCache, ToolActivity, make_message
from ..services.plugins.manager import list_plugin_modes
from ..services.session_log import finish_tool_activity, tool_argument_summary

router = APIRouter()

# Active agent/chat runs keyed by conversationId. The frontend's Stop button
# calls POST /chat/stop, which sets the matching abort event.
active_runs: dict[str, dict[str, Any]] = {}


def active_run_preview(conversation_id: str, owner: str) -> dict[str, Any] | None:
    run = active_runs.get(conversation_id)
    if not run or run["ownerId"] != owner or run["state"]["reply_saved"]:
        return None
    state = run["state"]
    return {
        "conversationId": conversation_id, "startedAt": run["startedAt"], "stage": state["current_stage"],
        "elapsedMs": int(time.time() * 1000) - run["startedAt"], "userTimestamp": run.get("userTimestamp"),
        "content": state["full_response"][-32_000:], "thinking": state["full_thinking"][-24_000:],
        "thinkingActive": state["thinking_active"], "timeline": state["timeline"],
        "engineUsage": state.get("engine_usage"), "approval": state.get("approval"),
        **({"workFiles": state["work_files"]} if state.get("work_files") else {}),
    }


# What counts as a CLOUD failure. This used to match "ollama error" anywhere in
# the message, so every local Ollama failure told the user "Cloud provider
# unavailable. Falling back to local models." while they were already on local
# models — a capability error like `400 ... does not support tools` on a local
# model was reported as a cloud outage. Only cloud-specific causes qualify now.
CLOUD_FAILURE_RE = re.compile(
    r"cloud|api[ _-]?key|authentication|unauthorized|ollama\.com|getaddrinfo",
    re.IGNORECASE,
)


def looks_like_cloud_failure(message: str) -> bool:
    return bool(CLOUD_FAILURE_RE.search(message or ""))


async def read_json_object(request: Request) -> dict[str, Any] | None:
    """Parse a request body that MUST be a JSON object.

    Returns None when the body is missing, malformed, or not an object
    (a wedged client can POST `null`). Callers map None to a 400 — this
    previously crashed as "'NoneType' object has no attribute 'get'" and
    returned a 500 that made the whole client look dead.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None
    return body if isinstance(body, dict) else None


@router.get("/background-processes")
async def background_processes() -> dict:
    return {"processes": get_background_processes()}


@router.post("")
async def chat_route(request: Request) -> Any:
    return await _start_chat(request)


@router.post("/remote-koding")
async def start_remote_koding(request: Request) -> Any:
    return await _start_chat(request, remote=True)


@router.get("/remote-koding/{conversation_id}/{run_id}")
async def remote_koding_status(conversation_id: str, run_id: str, request: Request, summary: bool = False) -> JSONResponse:
    owner = user_id_from_request(request)
    conversation = await get_conversation(conversation_id, owner)
    if not conversation or conversation.get("mode") != "agent":
        return JSONResponse({"error": "Koding session not found"}, status_code=404)
    record = (conversation.get("remoteRuns") or {}).get(run_id)
    if not record:
        return JSONResponse({"error": "Run not found"}, status_code=404)
    result = {**record, "id": run_id}
    active = active_runs.get(conversation_id)
    if record["status"] == "running":
        if not active or active.get("remoteId") != run_id or active["ownerId"] != owner:
            result.update(status="interrupted", error="The PC server restarted before Koding finished.")
        elif not summary:
            state = active["state"]
            result.update(stage=state["current_stage"], content=state["full_response"][-24_000:], thinking=state["full_thinking"][-24_000:],
                          timeline=state["timeline"], engineUsage=state.get("engine_usage"))
    if summary:
        result = {"id": run_id, "status": result["status"]}
    return JSONResponse(result)


async def _start_chat(request: Request, *, remote: bool = False) -> Any:
    conv_id: str | None = None
    conv_mode = "chat"
    conv_workspace_path: str | None = None
    run: dict[str, Any] | None = None

    try:
        owner_id = user_id_from_request(request)
        body = await read_json_object(request)
        if body is None:
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)
        remote_id = None
        replace_from: int | None = None
        if remote:
            remote_id = body.get("runId")
            project = body.get("conversationId")
            content = body.get("content")
            if (not isinstance(project, str) or not isinstance(remote_id, str) or not re.fullmatch(r"[a-f0-9]{32}", remote_id)
                    or not isinstance(content, str) or not content.strip()):
                return JSONResponse({"error": "A saved Koding session, run ID and message are required"}, status_code=400)
            saved = await get_conversation(project, owner_id)
            if not saved or saved.get("mode") != "agent" or not saved.get("workspacePath"):
                return JSONResponse({"error": "Saved Koding project not found"}, status_code=404)
            if remote_id in (saved.get("remoteRuns") or {}):
                return JSONResponse({"runId": remote_id, "conversationId": project}, status_code=202)
            workspace = saved["workspacePath"]
            if not os.path.isabs(workspace) or not resolve_workspace_root(workspace) or not os.path.isdir(workspace):
                return JSONResponse({"error": "This project folder is unavailable on the PC"}, status_code=409)
            model = await get_model_assignment("chat") or saved.get("model")
            body = {key: body.get(key) for key in ("reasoning", "kodingActionSettings", "temperature", "top_p",
                                                  "max_tokens", "planMode", "toolPermission")}
            body.update(model=model, mode="agent", autoApply=True, conversationId=project,
                        messages=[{"role": "user", "content": content.strip()}])
        model: str = body.get("model") or ""
        messages: list[dict[str, Any]] = body.get("messages") or []
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return JSONResponse({"error": "messages must be a list of objects"}, status_code=400)
        provided_conv_id: str | None = body.get("conversationId")
        turn = body.get("turn")
        if provided_conv_id and turn is not None:
            if not isinstance(turn, dict) or type(turn.get("messageCount")) is not int:
                return JSONResponse({"error": "Invalid conversation revision"}, status_code=400)
            replace_from = turn.get("replaceFrom")
            if replace_from is not None and type(replace_from) is not int:
                return JSONResponse({"error": "Invalid message to replace"}, status_code=400)
        requested_mode = body.get("mode")
        mode = requested_mode if requested_mode in ("agent", "work") else "chat"
        selection = body.get("reasoning", body.get("kodingReasoning") if mode == "agent" else None)
        reasoning = None
        if isinstance(selection, dict) and isinstance(selection.get("model"), str):
            effort, enabled = selection.get("effort"), selection.get("enabled")
            if isinstance(effort, str) and effort:
                reasoning = {"model": selection["model"], "effort": effort}
            elif isinstance(enabled, bool):
                reasoning = {"model": selection["model"], "enabled": enabled}
        req_workspace_path: str | None = body.get("workspacePath")
        temperature = body.get("temperature")
        top_p = body.get("top_p")
        max_tokens = body.get("max_tokens")
        user_name = body.get("userName")
        auto_apply: bool = body.get("autoApply") is True
        plan_mode = body.get("planMode")
        plan_mode = "on" if plan_mode == "on" else ("auto" if plan_mode == "auto" else "off")
        planning_enabled: bool = plan_mode != "off" if remote else body.get("planningEnabled") is True
        tool_permission = body.get("toolPermission")
        tool_permission = (
            tool_permission
            if tool_permission in ("read-only", "ask-each", "suggest", "auto-edit", "auto")
            else "auto"
        )

        if not model or not isinstance(messages, list) or not messages:
            return JSONResponse({"error": "model and messages are required"}, status_code=400)

        resume_state: dict[str, Any] | None = None
        selected_id = body.get("pluginItemId")
        if selected_id is not None and (not isinstance(selected_id, str) or not selected_id):
            return JSONResponse({"error": "Invalid plugin item"}, status_code=400)
        if provided_conv_id:
            existing = await get_conversation(provided_conv_id, owner_id)
            if not existing:
                return JSONResponse({"error": "Conversation not found"}, status_code=404)
            conv_id = provided_conv_id
            conv_mode = existing.get("mode") or "chat"
            conv_workspace_path = existing.get("workspacePath") or req_workspace_path
            if remote:
                messages = [*existing["messages"], *messages]
            plugin_mode_id = existing.get("pluginModeId")
            plugin_selection = existing.get("pluginSelection")
            if selected_id and plugin_selection and selected_id != plugin_selection.get("id"):
                return JSONResponse({"error": "This conversation already has a different selection"}, status_code=409)
            if selected_id and not plugin_selection and existing.get("messages"):
                return JSONResponse({"error": "Choose an item before starting the conversation"}, status_code=409)
            agent_state = existing.get("agentState")
            if (replace_from is None and existing.get("mode") == "agent" and isinstance(agent_state, dict)
                    and (agent_state.get("history") or agent_state.get("pendingPlan"))):
                resume_state = agent_state
            # First message in an agent session: agentState is None (every
            # create_conversation sets it so) — .get() on None crashed with
            # "'NoneType' object has no attribute 'get'" and killed the request
            # with a 500 before any SSE byte was sent.
        else:
            plugin_mode_id = body.get("pluginModeId")
            if plugin_mode_id is not None:
                plugin_mode = next((item for item in await list_plugin_modes() if item["id"] == plugin_mode_id), None)
                if not plugin_mode or plugin_mode["baseMode"] != mode:
                    return JSONResponse({"error": "Plugin mode is unavailable or does not match the conversation mode"}, status_code=400)
            plugin_selection = None

        if selected_id and not plugin_selection:
            plugin_mode = next((item for item in await list_plugin_modes() if item["id"] == plugin_mode_id), None)
            selected = next((item for item in plugin_mode["welcome"]["items"] if item["id"] == selected_id), None) if plugin_mode else None
            if not selected or plugin_mode["baseMode"] != (conv_mode if provided_conv_id else mode):
                return JSONResponse({"error": "Plugin selection is unavailable"}, status_code=400)
            plugin_selection = {"id": selected["id"], "label": selected["label"], "instructions": selected["instructions"], "memory": plugin_mode["memory"]}

        if provided_conv_id:
            if plugin_selection and not existing.get("pluginSelection"):
                await update_conversation(conv_id, owner_id, {"pluginSelection": plugin_selection})
        else:
            new_conv = await create_conversation(model, owner_id, None, mode, req_workspace_path, plugin_mode_id, plugin_selection)
            conv_id = new_conv["id"]
            conv_mode = mode
            conv_workspace_path = new_conv.get("workspacePath") or req_workspace_path

        if conv_mode == "work" and (messages[-1].get("role") != "user"
                                    or not isinstance(messages[-1].get("content"), str)
                                    or not messages[-1]["content"].strip()):
            return JSONResponse({"error": "Enter a request for Work."}, status_code=400)
        pipeline_messages = messages
        if plugin_selection and plugin_selection.get("instructions"):
            pipeline_messages = [{"role": "system", "content": "Plugin mode instructions:\n" + plugin_selection["instructions"]}, *messages]

        memory_user_id: str | None = owner_id
        scoped_memory = bool(plugin_mode_id and plugin_selection and plugin_selection.get("memory") == "per-item")
        if scoped_memory:
            # Per-item memory is separate from normal chat and other items, and
            # the user's existing Memory setting controls whether it is used.
            memory_user_id = None
            if (await get_memory(owner_id)).get("enabled"):
                memory_user_id = plugin_memory_id(owner_id, plugin_mode_id, plugin_selection["id"])
                if not (await get_memory(memory_user_id)).get("enabled"):
                    await update_memory(memory_user_id, {"enabled": True})

        journal = list((existing if provided_conv_id else new_conv).get("fileChanges") or [])
        journal_updates: list[asyncio.Task] = []

        def on_file_written(write: dict[str, Any], emit: Any) -> None:
            """Record the first pre-change version and latest agent version."""
            raw_path = write.get("path") or ""
            path = os.path.abspath(os.path.join(conv_workspace_path or "", raw_path))
            original = write.get("originalContent")
            deleted = write.get("changeType") == "deleted"
            latest = None
            snapshot_available = deleted
            if not deleted:
                try:
                    if os.path.getsize(path) <= 1024 * 1024:
                        with open(path, "r", encoding="utf-8", newline="") as stream:
                            latest = stream.read()
                        snapshot_available = True
                except (OSError, UnicodeError):
                    pass
            old = next((item for item in journal if item.get("filePath") == path), None)
            if old:
                original = old.get("originalContent")
                original_available = old.get("originalAvailable", False)
            else:
                original_available = write.get("changeType") == "created" or isinstance(original, str)
            kind = "created" if original is None and original_available else "deleted" if deleted else "edited"
            journal[:] = [item for item in journal if item.get("filePath") != path]
            if not (kind == "created" and deleted):
                journal.insert(0, {"filePath": path, "fileName": os.path.basename(path), "changeType": kind,
                                   "originalContent": original, "originalAvailable": original_available,
                                   "expectedContent": latest, "snapshotAvailable": snapshot_available})
            snapshot = [dict(item) for item in journal]
            journal_updates.append(asyncio.create_task(update_conversation(conv_id, owner_id, {"fileChanges": snapshot})))
            emit({"type": "file_written", "path": path, "changeType": write.get("changeType"),
                  "originalContent": write.get("originalContent"), "expectedContent": latest,
                  "snapshotAvailable": snapshot_available})

        active_conv_id = conv_id
        if remote_id and remote_id in (existing.get("remoteRuns") or {}):
            return JSONResponse({"runId": remote_id, "conversationId": active_conv_id}, status_code=202)
        engine_conversation_id = sha256(json.dumps([owner_id, active_conv_id]).encode("utf-8")).hexdigest()
        # Reject a new run while the previous one for this conversation is
        # still executing — otherwise a "stuck" agent (long thinking, churn)
        # keeps running in the background and a new message appears to be
        # ignored (the old run's output keeps streaming over it).
        existing_run = active_runs.get(conv_id)
        if existing_run:
            if remote_id and existing_run.get("remoteId") == remote_id and existing_run["ownerId"] == owner_id:
                return JSONResponse({"runId": remote_id, "conversationId": active_conv_id}, status_code=202)
            log_info("[chat] Rejected new message — previous run still executing")
            return JSONResponse({"error": "A response is still being generated for this conversation. Press stop first, then send your message."}, status_code=409)
        if provided_conv_id and turn is not None:
            current = existing["messages"]
            if turn["messageCount"] != len(current) or turn.get("lastTimestamp") != (current[-1].get("timestamp") if current else None):
                return JSONResponse({"error": "This conversation changed on another device. Review the latest messages and try again."}, status_code=409)
            if replace_from is not None and (not 0 <= replace_from < len(current) or current[replace_from]["role"] != "user"
                                             or messages[-1].get("role") != "user"):
                return JSONResponse({"error": "Invalid message to replace"}, status_code=400)

        timeline: list[ToolActivity] = []
        work_result_files: list[dict] = []
        state = {"full_response": "", "full_thinking": "", "thinking_active": False, "current_stage": "", "reply_saved": False,
                 "sources": [], "timeline": timeline, "work_files": work_result_files}
        signal = asyncio.Event()

        run = {"signal": signal, "ownerId": owner_id, "remoteId": remote_id, "state": state,
               "startedAt": int(time.time() * 1000)}
        active_runs[active_conv_id] = run
        last_message = messages[-1]
        if last_message.get("role") == "user":
            saved_content = last_message.get("content", "") if conv_mode == "work" else persist_data_urls(last_message.get("content", ""))
            saved_conversation = await add_message(active_conv_id, owner_id, make_message("user", saved_content), replace_from=replace_from)
            if saved_conversation:
                run["userTimestamp"] = saved_conversation["messages"][-1]["timestamp"]

        remote_records = {}
        if remote_id:
            remote_records = dict(list((existing.get("remoteRuns") or {}).items())[-19:])
            remote_records[remote_id] = {"status": "running", "startedAt": int(time.time() * 1000)}
            await update_conversation(active_conv_id, owner_id, {"remoteRuns": remote_records})

        last_agent_state: dict[str, Any] | None = None
        checkpoint_task: asyncio.Task | None = None
        checkpoint_closed = False

        async def stream_generator():

            queue: asyncio.Queue[str | None] = asyncio.Queue()
            last_usage: EngineUsage | None = None
            reply_meta: dict[str, Any] = {}
            saved_cache: PromptCache | None = existing.get("sessionPromptCache") if provided_conv_id else None
            session_cache = saved_cache

            async def save_reply(stopped: bool = False) -> None:
                nonlocal saved_cache
                if state["reply_saved"]:
                    return
                has_reply = bool(state["full_response"] or timeline or work_result_files)
                if session_cache is not None and session_cache != saved_cache:
                    await update_conversation(active_conv_id, owner_id, {"sessionPromptCache": session_cache}, touch=not has_reply)
                    saved_cache = session_cache
                if not has_reply:
                    return
                content = state["full_response"]
                if stopped and content:
                    content += " [stopped]"
                activity = [{**event, "status": "error" if event["status"] == "running" else event["status"]}
                            for event in timeline]
                await add_message(
                    active_conv_id, owner_id,
                    make_message("assistant", content, thinking=state["full_thinking"] or None,
                                 sources=state["sources"] or None, durationMs=int(time.time() * 1000) - run["startedAt"],
                                 **reply_meta, **({"timeline": activity} if conv_mode in ("agent", "work") else {}),
                                 **({"workFiles": work_result_files.copy()} if work_result_files else {}),
                                 **({"engineUsage": last_usage} if last_usage is not None else {})),
                )
                state["reply_saved"] = True

            def emit(data: dict[str, Any]) -> None:
                if remote or signal.is_set():
                    return
                queue.put_nowait(f"data: {json.dumps(data, ensure_ascii=False)}\n\n")

            emit({"type": "conversationId", "conversationId": active_conv_id})

            # Keepalive: some agent rounds (slow models, long thinking) produce
            # NO output for minutes. Without these pings the client's idle
            # watchdog (120s) aborts the connection mid-run and the user sees
            # the reply "end like nothing". The client ignores unknown types.
            async def keepalive_pinger() -> None:
                while True:
                    await asyncio.sleep(20)
                    if signal.is_set():
                        return
                    queue.put_nowait("data: {\"type\": \"ping\"}\n\n")

            # Watch for client disconnect → abort the run (best effort).
            async def watch_disconnect() -> None:
                try:
                    while True:
                        await asyncio.sleep(0.5)
                        if await request.is_disconnected():
                            if not signal.is_set():
                                signal.set()
                                log_info("[chat] Client disconnected, aborting pipeline")
                            return
                except Exception:  # noqa: BLE001
                    pass

            def on_chunk(chunk: str) -> None:
                if signal.is_set():
                    return
                state["thinking_active"] = False
                state["full_response"] += chunk
                emit({"type": "chunk", "content": chunk})

            def on_thinking(chunk: str) -> None:
                if signal.is_set():
                    return
                state["thinking_active"] = True
                state["full_thinking"] += chunk
                emit({"type": "thinking", "content": chunk})

            def on_stage(stage: str) -> None:
                state["current_stage"] = stage
                if stage not in ("agent:thinking", "agent:working", "agent:plan", "chat:thinking", "work:thinking"):
                    state["thinking_active"] = False
                emit({"type": "stage", "stage": stage})

            def on_metrics(metrics: dict[str, Any]) -> None:
                # Real generation stats from Ollama's final stream chunk —
                # the client turns this into the tokens/s badge.
                eval_count = int(metrics.get("eval_count") or 0)
                eval_duration_ns = int(metrics.get("eval_duration_ns") or 0)
                if eval_count > 0 and eval_duration_ns > 0:
                    reply_meta.update(evalCount=eval_count, tokensPerSecond=round(eval_count / (eval_duration_ns / 1e9), 1))
                    emit({
                        "type": "metrics",
                        "evalCount": eval_count,
                        "evalDurationMs": round(eval_duration_ns / 1e6),
                        "tokensPerSecond": reply_meta["tokensPerSecond"],
                    })

            def on_usage(usage: EngineUsage | None, completed: bool = True) -> None:
                nonlocal last_usage, session_cache
                if completed:
                    last_usage = usage
                if usage is not None:
                    cache = usage.get("promptCache")
                    if completed and cache and cache["cachedTokens"] + cache["uncachedTokens"] > 0:
                        cached = cache["cachedTokens"] + (session_cache["cachedTokens"] if session_cache else 0)
                        uncached = cache["uncachedTokens"] + (session_cache["uncachedTokens"] if session_cache else 0)
                        session_cache = {"cachedTokens": cached, "uncachedTokens": uncached, "hitRate": cached / (cached + uncached)}
                    if session_cache is not None:
                        usage = {**usage, "sessionPromptCache": session_cache}
                    state["engine_usage"] = usage
                    emit({"type": "engine_usage_progress", "conversationId": active_conv_id, "usage": usage})

            def on_narration(text: str) -> None:
                if signal.is_set():
                    return
                # Model's own words between tool calls ("Now let me write the
                # movement function") — timeline event, not chat content.
                emit({"type": "narration", "content": text})

            def on_notice(text: str) -> None:
                if not signal.is_set():
                    emit({"type": "agent_notice", "content": text})

            def on_tool(call: dict[str, Any]) -> None:
                state["thinking_active"] = False
                tool, args = call.get("tool"), call.get("args")
                if isinstance(tool, str):
                    timeline.append({"type": "tool", "tool": tool,
                                     "args": tool_argument_summary(tool, args if isinstance(args, dict) else {}),
                                     "status": "running"})
                emit({"type": "agent_tool", "tool": tool, "args": args})

            def on_tool_result(result: dict[str, Any]) -> None:
                tool, ok = result.get("tool"), bool(result.get("ok"))
                finish_tool_activity(timeline, tool, ok)
                emit({"type": "agent_tool_result", "tool": tool, "ok": ok, "output": result.get("output")})

            def on_work_file(file: dict[str, Any]) -> None:
                if any(item["id"] == file["id"] for item in work_result_files):
                    return
                work_result_files.append(file)
                emit({"type": "work_file", "file": file})

            def on_model_info(model: str, source: str) -> None:
                reply_meta.update(generatedBy=model, modelSource=source)
                emit({"type": "model_info", "model": model, "source": source})

            def on_approval_request(key: str, tool: str, args: dict[str, Any]) -> None:
                state["thinking_active"] = False
                state["approval"] = {"key": key, "tool": tool, "args": args}
                emit({"type": "agent_approval_request", **state["approval"]})

            def on_sources(sources: list[dict[str, str]]) -> None:
                # Pages the web search actually used. Kept in run state so they
                # persist with the assistant message — without that they would
                # vanish the moment the conversation is reloaded.
                if signal.is_set() or not sources:
                    return
                known = {s.get("url") for s in state["sources"]}
                for s in sources:
                    if s.get("url") and s["url"] not in known:
                        known.add(s["url"])
                        state["sources"].append({"title": s.get("title") or s["url"], "url": s["url"]})
                emit({"type": "sources", "sources": state["sources"]})

            def on_resume_state(resume: dict[str, Any]) -> None:
                nonlocal last_agent_state, checkpoint_task
                last_agent_state = resume

                async def save_checkpoint() -> None:
                    if not checkpoint_closed and last_agent_state is resume and active_runs.get(active_conv_id) is run:
                        await update_conversation(active_conv_id, owner_id, {"agentState": resume}, touch=False)

                checkpoint_task = asyncio.create_task(save_checkpoint())

            # Run the pipeline as a background task so SSE chunks are yielded
            # to the client the moment they are emitted — not after generation
            # finishes. The queue is the bridge between the two.
            async def run_pipeline_task() -> None:
                nonlocal checkpoint_closed
                terminal = {"status": "stopped"}
                try:
                    await run_pipeline(
                        {
                            "model": model,
                            "messages": pipeline_messages,
                            "mode": conv_mode,
                            "workspacePath": conv_workspace_path,
                            "signal": signal,
                            "onStage": on_stage,
                            "onChunk": on_chunk,
                            "onThinking": on_thinking,
                            "onNarration": on_narration,
                            "onNotice": on_notice,
                            "userId": owner_id,
                            "memoryUserId": memory_user_id,
                            "userName": user_name,
                            "planningEnabled": planning_enabled,
                            "autoApply": auto_apply,
                            "onAgentTool": on_tool,
                            "onToolResult": on_tool_result,
                            "onWorkFile": on_work_file,
                            "onFileWritten": lambda w: on_file_written(w, emit),
                            "onAgentCommand": lambda cmd: emit({"type": "agent_command", "command": cmd.get("command"), "output": cmd.get("output"), "failed": cmd.get("failed")}),
                            "onQuestion": lambda key, q: emit({"type": "agent_question", "key": key, "question": q}),
                            "onApprovalRequest": on_approval_request,
                            "onBrowserAction": None if remote else lambda action: emit({"type": "agent_browser_action", **action}),
                            "onPlan": lambda plan: emit({"type": "plan", "plan": plan}),
                            "planMode": plan_mode,
                            "onResumeState": on_resume_state,
                            "onMetrics": on_metrics,
                            "onUsage": on_usage,
                            "onSources": on_sources,
                            "onModelInfo": on_model_info,
                            "conversationId": active_conv_id,
                            "engineConversationId": engine_conversation_id,
                            "resumeState": resume_state,
                            "temperature": temperature,
                            "top_p": top_p,
                            "max_tokens": max_tokens,
                            "toolPermission": tool_permission,
                            "remoteKoding": remote,
                            "kodingActionSettings": body.get("kodingActionSettings"),
                            "reasoning": reasoning,
                        }
                    )

                    if not signal.is_set():
                        checkpoint_closed = True
                        await save_reply()
                        if last_usage is not None:
                            final_usage = {**last_usage, "sessionPromptCache": session_cache} if session_cache else last_usage
                            emit({"type": "engine_usage", "conversationId": active_conv_id, "usage": final_usage})
                    if active_conv_id and not signal.is_set():
                        final_state = (
                            {"history": [], "pendingPlan": last_agent_state.get("pendingPlan")}
                            if last_agent_state and last_agent_state.get("pendingPlan")
                            else None
                        )
                        await update_conversation(active_conv_id, owner_id, {"agentState": final_state}, touch=False)
                    emit({"type": "done", "stage": state["current_stage"]})
                    if not signal.is_set():
                        terminal = {"status": "completed"}

                    # Async memory extraction after response is complete
                    if conv_mode != "work" and state["full_response"] and last_message.get("role") == "user" and not signal.is_set():
                        try:
                            memory = await get_memory(memory_user_id) if memory_user_id else None
                            if memory and memory.get("enabled") and not (scoped_memory and selected_id):
                                user_text = strip_image_markers(last_message.get("content", ""))
                                if user_text:
                                    extraction = extract_memory_from_turn(memory_user_id, user_text, owner_id) if scoped_memory else extract_memory_from_turn(memory_user_id, user_text)
                                    asyncio.create_task(extraction)
                        except Exception as e:  # noqa: BLE001
                            log_error("[chat] Failed to check memory:", e)
                except asyncio.CancelledError:
                    if signal.is_set():
                        log_info("[chat] Pipeline aborted (stop requested)")
                    raise
                except Exception as e:  # noqa: BLE001
                    if signal.is_set():
                        log_info("[chat] Pipeline aborted (stop requested)")
                    else:
                        checkpoint_closed = True
                        message = str(e) or "Unknown error"
                        terminal = {"status": "failed", "error": message}
                        log_error("[chat] Pipeline error:", message)
                        is_cloud_error = conv_mode != "work" and looks_like_cloud_failure(message)
                        if is_cloud_error:
                            emit({"type": "stage", "stage": "cloud:unavailable"})
                        await save_reply()
                        emit({"type": "error", "error": message})
                        if active_conv_id:
                            await update_conversation(active_conv_id, owner_id, {"agentState": None}, touch=False)
                finally:
                    if checkpoint_task:
                        await checkpoint_task
                    await save_reply(stopped=signal.is_set())
                    if journal_updates:
                        await asyncio.gather(*journal_updates, return_exceptions=True)
                    if remote_id:
                        remote_records[remote_id].update(**terminal, finishedAt=int(time.time() * 1000))
                        await update_conversation(active_conv_id, owner_id, {"remoteRuns": remote_records})
                    if active_runs.get(active_conv_id) is run:
                        active_runs.pop(active_conv_id, None)
                    queue.put_nowait(None)

            if remote:
                await run_pipeline_task()
                return
            watcher = asyncio.create_task(watch_disconnect())
            pinger = asyncio.create_task(keepalive_pinger())
            worker = asyncio.create_task(run_pipeline_task())

            # Pump the queue while the pipeline runs concurrently
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield item
            finally:
                # Client disconnected or stream closed mid-run — stop the work.
                if not worker.done():
                    signal.set()
                    try:
                        await asyncio.wait_for(asyncio.shield(worker), timeout=5.0)
                    except Exception:  # noqa: BLE001
                        worker.cancel()
                watcher.cancel()
                pinger.cancel()

        if remote:
            async def run_detached() -> None:
                async for _ in stream_generator():
                    pass

            run["task"] = asyncio.create_task(run_detached())
            return JSONResponse({"runId": remote_id, "conversationId": active_conv_id}, status_code=202)

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except Exception as e:  # noqa: BLE001
        if run and active_runs.get(conv_id) is run:
            active_runs.pop(conv_id, None)
        log_error("[chat] Route error:", e)
        return JSONResponse({"error": str(e) or "Chat request failed"}, status_code=500)


@router.post("/stop")
async def stop(request: Request) -> dict:
    try:
        owner_id = user_id_from_request(request)
        body = await read_json_object(request)
        if body is None:
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)
        conversation_id = body.get("conversationId")
        if not conversation_id or not isinstance(conversation_id, str):
            return JSONResponse({"error": "conversationId is required"}, status_code=400)
        run = active_runs.get(conversation_id)
        if not run:
            return {"ok": True, "alreadyStopped": True}
        if run["ownerId"] != owner_id:
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        run["signal"].set()
        log_info(f"[chat] Run stopped via /stop (conversation {conversation_id})")
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        log_error("[chat] Stop route error:", e)
        return JSONResponse({"error": str(e) or "Failed to stop"}, status_code=500)


@router.post("/browser-close")
async def browser_close(request: Request) -> JSONResponse:
    owner_id = user_id_from_request(request)
    body = await read_json_object(request)
    conversation_id = body.get("conversationId") if body else None
    if not isinstance(conversation_id, str) or not conversation_id:
        return JSONResponse({"error": "conversationId is required"}, status_code=400)
    if not await get_conversation(conversation_id, owner_id):
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    await close_conversation_resources(owner_id, conversation_id)
    return JSONResponse({"ok": True})


@router.post("/browser-result")
async def browser_result(request: Request) -> JSONResponse:
    owner_id = user_id_from_request(request)
    body = await read_json_object(request)
    if not body or not isinstance(body.get("key"), str) or not isinstance(body.get("result"), dict):
        return JSONResponse({"error": "key and result are required"}, status_code=400)
    result = body["result"]
    if len(json.dumps(result)) > 4_100_000:
        return JSONResponse({"error": "Browser result is too large"}, status_code=413)
    if not resolve_browser_action(body["key"], owner_id, result):
        return JSONResponse({"error": "No pending browser action for this user"}, status_code=404)
    return JSONResponse({"ok": True})


@router.post("/answer")
async def answer(request: Request) -> dict:
    try:
        body = await read_json_object(request)
        if body is None:
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)
        key = body.get("key")
        if not key or not isinstance(key, str):
            return JSONResponse({"error": "key is required"}, status_code=400)
        answer_text = body.get("answer")
        ok = resolve_pending_question(key, answer_text[:2000] if isinstance(answer_text, str) else "")
        if not ok:
            return JSONResponse({"error": "No pending question for that key"}, status_code=404)
        return {"success": True}
    except Exception as e:  # noqa: BLE001
        log_error("[chat] Answer route error:", e)
        return JSONResponse({"error": str(e) or "Failed to answer"}, status_code=500)


@router.post("/approve")
async def approve(request: Request) -> dict:
    try:
        body = await read_json_object(request)
        if body is None:
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)
        key = body.get("key")
        if not key or not isinstance(key, str):
            return JSONResponse({"error": "key is required"}, status_code=400)
        owner = user_id_from_request(request)
        run = next((run for run in active_runs.values()
                    if run["ownerId"] == owner and (run["state"].get("approval") or {}).get("key") == key), None)
        if run is None or not resolve_pending_approval(key, body.get("approved") is True):
            return JSONResponse({"error": "No pending approval for that key"}, status_code=404)
        run["state"]["approval"] = None
        return {"success": True}
    except Exception as e:  # noqa: BLE001
        log_error("[chat] Approve route error:", e)
        return JSONResponse({"error": str(e) or "Failed"}, status_code=500)


@router.post("/title")
async def title(request: Request) -> dict:
    try:
        body = await read_json_object(request)
        if body is None:
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)
        message = body.get("message")
        if not message:
            return {"title": "New Chat"}
        cleaned = strip_image_markers(message)[:200]
        if not cleaned:
            return {"title": "New Chat"}

        title_text = ""
        try:
            resolved = await get_resolved_model("chat")
            title_model = resolved["model"]
            title_source = resolved["source"]
            cloud_settings = await get_cloud_settings() if title_source == "cloud" else None
            log_info(f"[chat/title] Model: {title_model} (source: {title_source})")
            title_text = await ollama_chat(
                title_model,
                [
                    {
                        "role": "system",
                        "content": "Generate a short, descriptive title (max 6 words, no quotes, no punctuation at end) for a conversation that starts with this message. Only output the title, nothing else.",
                    },
                    {"role": "user", "content": cleaned},
                ],
                StreamOptions(
                    temperature=0.3,
                    max_tokens=20,
                    base_url=(cloud_settings or {}).get("cloudEndpoint") or None,
                    api_key=(cloud_settings or {}).get("cloudApiKey") or None,
                ),
            )
        except Exception as e:  # noqa: BLE001
            log_error("[chat] Title generation failed:", e)

        final_title = (
            title_text
            .strip()
            .strip('"\'')
            .replace("_", " ")
            .replace("-", " ")
            .replace("—", " ")
            .replace("–", " ")
            .replace("*", " ")
            .replace("/", " ")
            .replace("\\", " ")
        )
        # Keep only readable characters (mirrors the TS regex approach)
        final_title = re.sub(r"[^a-zA-Z0-9\s'?!,.:;@#$%&()+\[\]{}|]", " ", final_title)
        final_title = re.sub(r"\s+", " ", final_title).strip()[:60] or "New Chat"
        return {"title": final_title}
    except Exception as e:  # noqa: BLE001
        log_error("[chat] Title route error:", e)
        return {"title": "New Chat"}
