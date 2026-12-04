"""Client for the Kasalix AI Engine's private, same-user loopback API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx

if TYPE_CHECKING:
    from .ollama_client import StreamOptions


class EngineError(RuntimeError):
    pass


_loopback = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})\Z")
_generation = asyncio.Lock()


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
        return [{**m, "name": m["id"], "model": m["id"], "size": m.get("bytes", 0),
                 "provider": "kasalix", "supportsThinking": _thinking_capability(m)} for m in await _models(client)]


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


async def _ready(client: httpx.AsyncClient, state: dict, model: str, context: int, vision: bool) -> dict:
    instance = state["instanceId"]
    desired = lambda s: ((s.get("model") or {}).get("id") == model
                         and s.get("context") == context and bool(s.get("vision")) == vision)
    if state.get("generating") or (state.get("phase") == "loading" and not desired(state)):
        raise EngineError("Kasalix AI Engine is busy with another request. Try again when it finishes.")
    if not desired(state) or state.get("phase") not in ("ready", "loading"):
        response = await client.post("/api/model", json={"model": model, "context": context, "vision": vision}, timeout=10)
        await _check(response)
        state = await _status(client, instance)
    try:
        async with asyncio.timeout(300):
            while True:
                if desired(state) and state.get("phase") == "ready" and not state.get("generating"):
                    return state
                if state.get("phase") == "error":
                    raise EngineError(_error(state, "Kasalix AI Engine could not load the model."))
                await asyncio.sleep(0.4)
                state = await _status(client, instance)
    except TimeoutError as error:
        raise EngineError("Kasalix AI Engine did not finish loading the model in time.") from error


async def generate(model: str, messages: list[dict], on_chunk, opts: StreamOptions, context: int) -> dict:
    request_id = uuid4().hex
    target: tuple[httpx.AsyncClient, str] | None = None
    chunks: list[str] = []
    metrics = {"eval_count": 0, "eval_duration_ns": 0}
    finish_reason = None

    async def run() -> None:
        nonlocal target, finish_reason
        async with _generation, _connect() as (client, status):
            entry = next((m for m in await _models(client) if m["id"] == model), None)
            if entry is None:
                raise EngineError("Choose an available Kasalix model. Add GGUF models in the engine app.")
            # Keep vision enabled for subsequent text turns in the same session.
            vision = bool(entry.get("supportsImages") and (any(m.get("images") for m in messages)
                          or ((status.get("model") or {}).get("id") == model and status.get("vision"))))
            wire_messages = _messages(messages, vision)
            status = await _ready(client, status, model, context, vision)
            loaded_model = status["model"]
            reports_thinking = "supportsThinking" in entry or "supportsThinking" in loaded_model
            thinking = _thinking_capability(loaded_model)
            if thinking is None:
                thinking = _thinking_capability(entry)
            if opts.think is True and thinking is None and reports_thinking:
                thinking = await _probe_thinking(client, model)
            # A configured server maximum also supplies the default for clients without a limit.
            configured = os.environ.get("KASALIX_ENGINE_MAX_OUTPUT_TOKENS", "")
            maximum = int(configured) if re.fullmatch(r"[1-9][0-9]{0,5}", configured) else None
            requested = opts.max_tokens if type(opts.max_tokens) is int and opts.max_tokens > 0 else maximum or 1024
            max_output = max(1, min(requested, maximum or requested, status["activeContext"] - 1))
            body = {"model": model, "requestId": request_id, "stream": True, "messages": wire_messages,
                    "max_tokens": max_output, "cache_prompt": True}
            if thinking is not False:
                # Older engines accept the flag but do not expose capability metadata.
                can_enable_thinking = thinking is True or not reports_thinking
                body["chat_template_kwargs"] = {"enable_thinking": opts.think is True and can_enable_thinking}
            if isinstance(opts.output_format, dict):
                body["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "chat_response", "schema": opts.output_format,
                }}
            elif opts.output_format == "json":
                body["response_format"] = {"type": "json_object"}
            if opts.temperature is not None:
                body["temperature"] = opts.temperature
            if opts.top_p is not None:
                body["top_p"] = opts.top_p
            await _status(client, status["instanceId"])
            target = (client, status["instanceId"])
            async with client.stream("POST", "/v1/chat/completions", json=body) as response:
                await _check(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    if not data:
                        continue
                    event = json.loads(data)
                    if event.get("error"):
                        raise EngineError(_error(event, "Kasalix AI Engine ended the request with an error."))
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
                        if opts.on_metrics:
                            opts.on_metrics(metrics.copy())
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
