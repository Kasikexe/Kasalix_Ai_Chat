"""Client for the Kasalix AI Engine's private, same-user loopback API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx

from .models import EngineUsage

if TYPE_CHECKING:
    from .ollama_client import StreamOptions


class EngineError(RuntimeError):
    pass


_loopback = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})\Z")
_admission = asyncio.Lock()
_reserved: dict[str, int] = {}
_poll_interval = 0.25


def _descriptor() -> tuple[str, str | None]:
    override = os.environ.get("KASALIX_ENGINE_URL")
    if override:
        base, instance = override, None
    else:
        directory = os.environ.get("LOCALAPPDATA")
        if not directory:
            raise EngineError("Open Kasalix AI Engine on the server computer.")
        path = Path(directory) / "KasalixAiEngine" / "connection.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            base, instance = record["baseUrl"], record["instanceId"]
            if type(record["apiVersion"]) is not int or record["apiVersion"] != 1 or not isinstance(instance, str) or not instance:
                raise ValueError("Unsupported engine API")
        except (OSError, TypeError, ValueError, KeyError) as error:
            raise EngineError("Open Kasalix AI Engine on the server computer.") from error
    port = _loopback.fullmatch(base) if isinstance(base, str) else None
    if not port or int(port[1]) > 65535:
        raise EngineError("Kasalix AI Engine must publish an IPv4 loopback address.")
    return base, instance


def _error(payload: Any, fallback: str) -> str:
    value = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(value, dict):
        value = value.get("message")
    return value if isinstance(value, str) and value else fallback


async def _check(response: httpx.Response) -> None:
    if response.is_success:
        return
    await response.aread()
    try:
        detail = _error(response.json(), response.reason_phrase)
    except ValueError:
        detail = response.reason_phrase
    raise EngineError(f"Kasalix AI Engine ({response.status_code}): {detail}")


async def _status(client: httpx.AsyncClient, instance: str | None) -> dict:
    response = await client.get("/api/status", timeout=4)
    await _check(response)
    status = response.json()
    if (status.get("apiVersion") != 1 or not status.get("instanceId")
            or (instance is not None and status["instanceId"] != instance)):
        raise EngineError("Kasalix AI Engine restarted. Try again to reconnect.")
    return status


@asynccontextmanager
async def _connect():
    base, instance = _descriptor()
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=httpx.Timeout(900, connect=3)) as client:
            state = await _status(client, instance)
            yield client, state
    except httpx.TransportError as error:
        raise EngineError("Kasalix AI Engine disconnected. Check the engine and try again.") from error


async def _models(client: httpx.AsyncClient) -> list[dict]:
    response = await client.get("/api/models", timeout=10)
    await _check(response)
    return [m for m in response.json().get("models", []) if m.get("id") and not m.get("error")]


def _thinking_capability(entry: dict) -> bool | None:
    value = entry.get("supportsThinking")
    return value if isinstance(value, bool) else None


async def get_models() -> list[dict]:
    async with _connect() as (client, _):
        profiles = _model_profiles()
        return [{**m, "name": m["id"], "model": m["id"], "size": m.get("bytes", 0),
                 "supportsImages": m.get("supportsImages") is True
                 and profiles.get(m["id"], {}).get("vision") is not False,
                 "provider": "kasalix", "supportsThinking": _thinking_capability(m)} for m in await _models(client)]


def _model_profiles() -> dict:
    settings_path = os.environ.get("KASALIX_ENGINE_MODEL_SETTINGS")
    if not settings_path:
        return {}
    try:
        profiles = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: value for key, value in profiles.items() if isinstance(value, dict)} if isinstance(profiles, dict) else {}


def _requested_context(entry: dict, configured: int) -> int:
    limit = entry.get("maxContext")
    limit = limit if type(limit) is int and limit > 0 else 131_072
    return max(min(512, limit), min(configured, limit))


async def context_window(model: str, configured: int) -> int:
    """Use the loaded context for this model or the size its next load will request."""
    configured = _model_profiles().get(model, {}).get("context", configured)
    async with _connect() as (client, state):
        loaded = state.get("model") or {}
        if loaded.get("id") == model:
            requested = _requested_context(loaded, configured)
            active = state.get("activeContext")
            if state.get("context") == requested and type(active) is int and active > 0:
                return active
            return requested
        entry = next((entry for entry in await _models(client) if entry["id"] == model), {})
        return _requested_context(entry, configured)


async def supports_thinking(model: str) -> bool | None:
    async with _connect() as (client, _):
        entry = next((entry for entry in await _models(client) if entry["id"] == model), {})
        return _thinking_capability(entry)


async def _probe_thinking(client: httpx.AsyncClient, model: str) -> bool | None:
    try:
        response = await client.post("/api/models/thinking", json={"model": model}, timeout=35)
        if not response.is_success:
            return None
        data = response.json()
    except (httpx.TransportError, ValueError):
        return None
    return _thinking_capability(data) if isinstance(data, dict) and data.get("model") == model else None


def _messages(messages: list[dict], vision: bool) -> list[dict]:
    # GGUF templates such as MiniCPM accept a single leading system message.
    # Koding adds context and action reminders throughout its internal history.
    # Merge those instructions here without changing the saved conversation.
    instructions = []
    result = []
    for message in messages:
        role, content = message["role"], message["content"]
        if role == "system" and isinstance(content, str):
            if content:
                instructions.append(content)
            continue
        if role == "tool" or message.get("tool_calls"):
            raise EngineError("Native tool calls are not enabled for this engine model.")
        if images := message.get("images"):
            if not vision:
                raise EngineError("Select a Kasalix model with image support to use these attachments.")
            content = [{"type": "text", "text": content}]
            for image in images:
                mime = "image/png" if image.startswith("iVBORw0KGgo") else "image/jpeg" if image.startswith("/9j/") else None
                if not mime:
                    raise EngineError("Kasalix AI Engine accepts PNG and JPEG images.")
                content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image}"}})
        result.append({"role": role, "content": content})
    return ([{"role": "system", "content": "\n\n".join(instructions)}] if instructions else []) + result


def _gui_settings() -> dict | None:
    settings_path = os.environ.get("KASALIX_SERVER_GUI_SETTINGS")
    if not settings_path:
        return None
    try:
        settings = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def _preferred_mtp(entry: dict, status: dict, edit_draft: bool | None = None) -> bool | None:
    settings = _gui_settings()
    if settings is None or entry.get("supportsMtp") is not True:
        return None
    if settings.get("engineUseMtp") is not True:
        return False
    if edit_draft is not None:
        return not edit_draft
    # Match the Engine's Edit Draft selection so a model can still load when
    # its existing or default drafting mode conflicts with MTP.
    if (status.get("model") or {}).get("id") == entry["id"]:
        return status.get("editDraft") is not True
    return not (entry.get("supportsEditDraft") is True and status.get("defaultEditDraft") is True)


def _selection(entry: dict, state: dict, messages: list[dict], context: int, profile: dict | None,
               parallel: int | None, occupied: int) -> dict:
    model = entry["id"]
    same_model = (state.get("model") or {}).get("id") == model
    has_images = any(message.get("images") for message in messages)
    profile_settings = profile or {}
    keep_vision = (profile is None or occupied > 0) and same_model and state.get("vision")
    vision = bool(entry.get("supportsImages") and profile_settings.get(
        "vision", has_images or keep_vision,
    ))
    if has_images and entry.get("supportsImages") and not vision:
        raise EngineError("Enable vision for this model in Kasalix Engine Settings to use image attachments.")
    selection = {"model": model, "context": _requested_context(entry, profile_settings.get("context", context)),
                 "vision": vision}
    if parallel is not None and type(state.get("parallelRequests")) is int:
        selection["parallelRequests"] = parallel
    mtp = profile_settings.get("mtp") if entry.get("supportsMtp") is True else None
    edit_draft = profile_settings.get("editDraft") if entry.get("supportsEditDraft") is True else None
    if edit_draft is None and profile is not None:
        edit_draft = bool(entry.get("supportsEditDraft") and state.get("defaultEditDraft") and mtp is not True)
    if mtp is None:
        mtp = _preferred_mtp(entry, state, edit_draft)
        if mtp is None and profile is not None and entry.get("supportsMtp"):
            mtp = False
    if edit_draft is True:
        mtp = False
    if mtp is not None:
        selection["mtp"] = mtp
    if edit_draft is not None:
        selection["editDraft"] = edit_draft
    if profile is not None:
        supported = entry.get("tuningOptions")
        tuning = profile.get("tuning", {})
        if isinstance(supported, list):
            selection["tuning"] = {key: value for key, value in tuning.items() if key in supported}
        elif tuning:
            raise EngineError("Update Kasalix AI Engine to use saved advanced model settings.")
    return selection


def _settings_match(status: dict, selection: dict) -> bool:
    if (status.get("model") or {}).get("id") != selection["model"]:
        return False
    applied = {"vision": False, "mtp": False, "editDraft": False, "tuning": {}, **status}
    return all(applied.get(key) == value for key, value in selection.items() if key != "model")


@asynccontextmanager
async def _queued_admission(on_waiting):
    async def report_wait() -> None:
        while True:
            on_waiting()
            await asyncio.sleep(1)

    ticker = asyncio.create_task(report_wait()) if on_waiting else None
    try:
        async with _admission:
            yield
    finally:
        if ticker:
            ticker.cancel()


@asynccontextmanager
async def _reserve_slot(client: httpx.AsyncClient, instance: str, entry: dict, messages: list[dict],
                        context: int, profile: dict | None, opts: StreamOptions):
    gui = _gui_settings()
    preferred = (gui or {}).get("engineParallelRequests")
    parallel = preferred if type(preferred) is int and 1 <= preferred <= 4 else (1 if gui is not None else None)
    load_deadline = None
    submitted = None

    # Only admission and model selection are serialized. Reservations include
    # requests whose HTTP headers have not arrived, so a reload cannot race them.
    async with _queued_admission(opts.on_waiting_for_engine):
        while True:
            state = await _status(client, instance)
            reported = state.get("activeRequests")
            active = reported if type(reported) is int and reported >= 0 else int(bool(state.get("generating")))
            local = _reserved.get(instance, 0)
            occupied = max(active, local)
            count = state.get("parallelRequests")
            capacity = count if type(count) is int and 1 <= count <= 4 else 1
            selection = _selection(entry, state, messages, context, profile, parallel, occupied)
            phase = state.get("phase")
            matches = _settings_match(state, selection)

            if matches and phase == "ready" and occupied < capacity:
                _reserved[instance] = local + 1
                break
            if phase == "error" and submitted is not None:
                raise EngineError(_error(state, "Kasalix AI Engine could not load the model."))
            if phase == "loading" or (submitted is not None and phase == "idle"):
                if load_deadline is None:
                    load_deadline = monotonic() + 300
                if monotonic() >= load_deadline:
                    raise EngineError("Kasalix AI Engine did not finish loading the model in time.")
            elif not occupied and (phase != "ready" or not matches):
                response = await client.post("/api/model", json=selection, timeout=10)
                if response.status_code != 409:
                    await _check(response)
                    submitted = selection
                    load_deadline = monotonic() + 300
                    continue
            else:
                load_deadline = None
            await asyncio.sleep(_poll_interval)

    try:
        yield state, selection
    finally:
        remaining = _reserved[instance] - 1
        if remaining:
            _reserved[instance] = remaining
        else:
            _reserved.pop(instance)


def _reply_usage(event: dict) -> EngineUsage | None:
    context = event.get("contextUsage")
    keys = ("usedTokens", "limitTokens", "promptTokens", "generatedTokens")
    if not isinstance(context, dict) or any(type(context.get(key)) is not int or context[key] < 0 for key in keys):
        return None
    if context["limitTokens"] == 0:
        return None
    usage: EngineUsage = {"contextUsage": {key: context[key] for key in keys}}
    cache = event.get("promptCache")
    if isinstance(cache, dict):
        cached, uncached, rate = cache.get("cachedTokens"), cache.get("uncachedTokens"), cache.get("hitRate")
        if (type(cached) is int and cached >= 0 and type(uncached) is int and uncached >= 0
                and type(rate) in (int, float) and 0 <= rate <= 1):
            usage["promptCache"] = {"cachedTokens": cached, "uncachedTokens": uncached, "hitRate": rate}
    return usage


def _usage_progress(event: dict, context_limit: int) -> EngineUsage | None:
    progress = event.get("prompt_progress")
    timing = event.get("timings")
    if isinstance(progress, dict):
        prompt, cached = progress.get("total"), progress.get("cache")
        generated = 0
    elif isinstance(timing, dict):
        cached, read, generated = timing.get("cache_n"), timing.get("prompt_n"), timing.get("predicted_n")
        if type(cached) is not int or type(read) is not int or read < 0:
            return None
        prompt = cached + read
    else:
        return None
    if (type(prompt) is not int or prompt <= 0 or type(cached) is not int or not 0 <= cached <= prompt
            or type(generated) is not int or generated < 0):
        return None
    return {
        "contextUsage": {"usedTokens": prompt + generated, "limitTokens": context_limit,
                         "promptTokens": prompt, "generatedTokens": generated},
        "promptCache": {"cachedTokens": cached, "uncachedTokens": prompt - cached, "hitRate": cached / prompt},
    }


async def generate(model: str, messages: list[dict], on_chunk, opts: StreamOptions, context: int) -> dict:
    request_id = uuid4().hex
    target: tuple[httpx.AsyncClient, str] | None = None
    chunks: list[str] = []
    metrics = {"eval_count": 0, "eval_duration_ns": 0}
    finish_reason = None
    if opts.on_usage:
        opts.on_usage(None, True)

    async def completion_body(client: httpx.AsyncClient, status: dict, selection: dict,
                              entry: dict, generation: dict) -> dict:
        wire_messages = _messages(messages, selection["vision"])
        loaded_model = status["model"]
        efforts = loaded_model.get("reasoningEfforts", entry.get("reasoningEfforts"))
        effort = opts.reasoning_effort if isinstance(efforts, list) and opts.reasoning_effort in efforts else None
        reports_thinking = "supportsThinking" in entry or "supportsThinking" in loaded_model
        thinking = _thinking_capability(loaded_model)
        if thinking is None:
            thinking = _thinking_capability(entry)
        if effort is None and opts.think is True and thinking is None and reports_thinking:
            thinking = await _probe_thinking(client, model)
        body = {"model": model, "requestId": request_id, "stream": True, "messages": wire_messages,
                "cache_prompt": generation.get("cache_prompt", True)}
        if opts.conversation_id:
            body["conversationId"] = opts.conversation_id
            if opts.on_usage:
                # The engine relays native progress and timing chunks from llama-server.
                body.update(return_progress=True, timings_per_token=True)
        if effort is not None:
            body["reasoning_effort"] = effort
        elif thinking is not False:
            # Older engines accept the flag but do not expose capability metadata.
            can_enable_thinking = thinking is True or not reports_thinking
            body["chat_template_kwargs"] = {"enable_thinking": opts.think is True and can_enable_thinking}
        if isinstance(opts.output_format, dict):
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "chat_response", "schema": opts.output_format,
            }}
        elif opts.output_format == "json":
            body["response_format"] = {"type": "json_object"}
        for key, default in (("temperature", opts.temperature), ("top_p", opts.top_p)):
            value = generation.get(key, default)
            if value is not None:
                body[key] = value
        return body

    @asynccontextmanager
    async def open_reply(client: httpx.AsyncClient, instance: str, entry: dict, profile: dict | None):
        nonlocal target
        while True:
            async with _reserve_slot(client, instance, entry, messages, context, profile, opts) as (state, selection):
                body = await completion_body(client, state, selection, entry, profile or {})
                latest = await _status(client, instance)
                if latest.get("phase") == "ready" and _settings_match(latest, selection):
                    target = (client, instance)
                    try:
                        async with client.stream("POST", "/v1/chat/completions", json=body) as response:
                            if response.status_code != 409:
                                await _check(response)
                                yield response, latest
                                return
                    finally:
                        target = None
            # A request from the desktop Engine app may have taken the last
            # slot after our status check. Recheck before retrying the POST.
            if opts.on_waiting_for_engine:
                opts.on_waiting_for_engine()
            await asyncio.sleep(_poll_interval)

    async def run() -> None:
        nonlocal finish_reason
        async with _connect() as (client, state):
            entry = next((m for m in await _models(client) if m["id"] == model), None)
            if entry is None:
                raise EngineError("Choose an available Kasalix model. Add GGUF models in the engine app.")
            profile = _model_profiles().get(model)
            usage = None
            last_progress_at = float("-inf")
            async with open_reply(client, state["instanceId"], entry, profile) as (response, status):
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        if opts.on_usage and usage is not None and not (opts.signal and opts.signal.is_set()):
                            opts.on_usage(usage, True)
                        if opts.on_metrics and metrics["eval_count"] > 0:
                            opts.on_metrics(metrics.copy())
                        return
                    if not data:
                        continue
                    event = json.loads(data)
                    if event.get("error"):
                        raise EngineError(_error(event, "Kasalix AI Engine ended the request with an error."))
                    if opts.on_usage and opts.conversation_id:
                        if event.get("requestId") == request_id and event.get("conversationId") == opts.conversation_id:
                            usage = _reply_usage(event) or usage
                        # Native events are already scoped to this HTTP stream. Reject conflicting echoes.
                        now = monotonic()
                        if (usage is None and now - last_progress_at >= 1
                                and event.get("requestId", request_id) == request_id
                                and event.get("conversationId", opts.conversation_id) == opts.conversation_id
                                and not (opts.signal and opts.signal.is_set())):
                            if progress := _usage_progress(event, status["activeContext"]):
                                opts.on_usage(progress, False)
                                last_progress_at = now
                    for choice in event.get("choices", []):
                        delta = choice.get("delta") or {}
                        if reasoning := delta.get("reasoning_content"):
                            if opts.on_thinking:
                                opts.on_thinking(reasoning)
                        if text := delta.get("content"):
                            chunks.append(text)
                            if on_chunk:
                                on_chunk(text)
                        finish_reason = choice.get("finish_reason") or finish_reason
                    if timing := event.get("timings"):
                        metrics.update(eval_count=int(timing.get("predicted_n") or 0),
                                       eval_duration_ns=int((timing.get("predicted_ms") or 0) * 1_000_000))
            raise EngineError("Kasalix AI Engine closed the response before it finished. Try again to reconnect.")

    async def stop() -> None:
        if target:
            client, instance = target
            with suppress(EngineError, httpx.HTTPError, RuntimeError):
                await _status(client, instance)
                await client.post("/api/stop", json={"id": request_id}, timeout=3)

    if not (opts.signal and opts.signal.is_set()):
        task = asyncio.create_task(run())
        watcher = asyncio.create_task(opts.signal.wait()) if opts.signal else None
        try:
            if watcher:
                await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
            if watcher and watcher.done() and not task.done():
                await stop()
            else:
                await asyncio.shield(task)
        except asyncio.CancelledError:
            await stop()
            raise
        finally:
            if watcher:
                watcher.cancel()
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    count, duration = metrics["eval_count"], metrics["eval_duration_ns"]
    return {"content": "".join(chunks), "toolCalls": [], "toolsEnabled": False, "metrics": metrics,
            "finishReason": finish_reason, "tokensPerSecond": round(count * 1e9 / duration, 1) if duration else 0}
