"""Model capability probing — mirrors backend/src/services/model-capabilities.ts.

Auto-detect tool/thinking support by probing Ollama once per model and
persisting the result to data/model-capabilities.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import hashlib
from datetime import datetime, timezone
from typing import Any

import httpx

from . import kasalix_client
from .config import get_data_dir, ollama_base_url, uses_kasalix_engine
from .logger import error as log_error, info as log_info

# v4: adds "vision" capability (raw-image preview screenshots). Old cache
# entries without "vision" are treated as stale and re-probed.
# v5: the tools probe now sends a REAL tool. v4 sent "tools": [] — an empty
# array is accepted by every model, so every model was cached as tools=True,
# including ones that hard-reject tool definitions (deepseek-v2). Those bogus
# entries must be re-probed, hence the bump.
# v6: cloud-hosted models (gemma4:31b) 404 on the LOCAL probe, so the name
# heuristics decided — and cached "tools=false, thinking=false, vision=false"
# for a model that thinks, calls tools and sees images. Loaded entries also
# dropped their "vision" flag, so every restart made previously-probed models
# look text-only. Both must be re-derived.
CACHE_VERSION = 6
PROBE_TIMEOUT_S = 15.0

_caps_cache: dict[str, dict[str, bool]] = {}
_tool_use_cache: dict[str, dict[str, Any]] = {}
_cache_loaded = False
# Single-flight probes: concurrent callers share one in-flight probe task
# instead of each hammering Ollama (3 client polls used to fire 3 identical
# probe requests, blocking /api/models for ~5s).
_inflight: dict[str, "asyncio.Task[dict[str, bool]]"] = {}


def _cache_file() -> str:
    return str(get_data_dir() / "model-capabilities.json")


async def load_cache() -> None:
    global _cache_loaded
    if _cache_loaded:
        return
    _cache_loaded = True
    try:
        with open(_cache_file(), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        models = data.get("models") or data  # v1 compat
        if isinstance(data.get("version"), (int, float)) and data["version"] < CACHE_VERSION:
            log_info(f"[capabilities] Cache version {data['version']} < {CACHE_VERSION} — clearing")
            return
        for model, caps in (models or {}).items():
            if isinstance(caps, dict) and "tools" in caps and "thinking" in caps:
                # vision belongs to the entry too — dropping it here made every
                # previously-probed model look text-only after a restart, so the
                # agent stopped using a model's own vision (and routed images to
                # the vision assignment instead).
                _caps_cache[model] = {
                    "tools": bool(caps["tools"]),
                    "thinking": bool(caps["thinking"]),
                    "vision": bool(caps["vision"]) if "vision" in caps else _fallback_vision(model),
                }
        checks = data.get("toolUseChecks") or {}
        if isinstance(checks, dict):
            _tool_use_cache.update({key: value for key, value in checks.items() if isinstance(value, dict)})
        log_info(f"[capabilities] Loaded {len(_caps_cache)} cached model capabilities")
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        log_error("[capabilities] Failed to load cache:", e)


async def save_cache() -> None:
    try:
        os.makedirs(get_data_dir(), exist_ok=True)
        with open(_cache_file(), "w", encoding="utf-8") as f:
            json.dump({"version": CACHE_VERSION, "models": _caps_cache, "toolUseChecks": _tool_use_cache}, f, indent=2)
    except Exception as e:  # noqa: BLE001
        log_error("[capabilities] Failed to save cache:", e)


# Ollama only validates tool support when the request carries at least one
# tool. `"tools": []` (what this probe used to send) therefore returned 200 for
# EVERY model, which is how deepseek-v2:16b got cached as tools=True even though
# Ollama answers `400 ... does not support tools` for any real tool.
_PROBE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "noop",
        "description": "Reports that the request arrived. Never call this.",
        "parameters": {"type": "object", "properties": {}},
    },
}

_BEHAVIOR_TOOL = {"type": "function", "function": {"name": "inspect_file", "description": "Inspect a project file.",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}


def _tool_use_key(model: str, endpoint: str) -> str:
    fingerprint = hashlib.sha256(endpoint.rstrip("/").encode("utf-8")).hexdigest()[:16]
    return f"{fingerprint}:{model}"


async def get_tool_use_test(model: str, endpoint: str | None = None) -> dict[str, Any] | None:
    await load_cache()
    return _tool_use_cache.get(_tool_use_key(model, endpoint or ollama_base_url()))


async def list_tool_use_tests() -> list[dict[str, Any]]:
    await load_cache()
    return sorted(_tool_use_cache.values(), key=lambda item: item.get("testedAt", ""), reverse=True)


async def recently_failed_tool_use(model: str, endpoint: str | None = None) -> bool:
    result = await get_tool_use_test(model, endpoint)
    if not result or result.get("status") != "failed":
        return False
    try:
        tested = datetime.fromisoformat(result["testedAt"])
        return 0 <= (datetime.now(timezone.utc) - tested).total_seconds() <= 7 * 86400
    except (ValueError, TypeError, KeyError):
        return False


async def test_model_tool_use(model: str, endpoint: str | None = None, api_key: str | None = None, source: str = "local") -> dict[str, Any]:
    """Test a single harmless synthetic call without executing any tool."""
    await load_cache()
    target = (endpoint or ollama_base_url()).rstrip("/")
    status, detail = "unknown", "The model could not be tested."
    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(f"{target}/api/chat", headers=headers, json={
                "model": model,
                "messages": [{"role": "user", "content": "Use inspect_file to inspect the file src/example.py. Do not answer until you call it."}],
                "tools": [_BEHAVIOR_TOOL], "stream": False,
                "options": {"temperature": 0, "num_predict": 256},
            })
        if response.status_code >= 400:
            detail = f"The model endpoint returned HTTP {response.status_code}."
        else:
            calls = response.json().get("message", {}).get("tool_calls") or []
            valid = False
            for call in calls:
                function = call.get("function") if isinstance(call, dict) else None
                if not isinstance(function, dict):
                    continue
                args = function.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        continue
                if function.get("name") == "inspect_file" and isinstance(args, dict) and args.get("path") == "src/example.py":
                    valid = True
            status = "passed" if valid else "failed"
            detail = "The model produced the requested call with valid arguments." if valid else "The model did not produce the requested call with valid arguments."
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError):
        detail = "The model endpoint was unavailable, timed out, or returned an invalid response."
    result = {"model": model, "source": source, "status": status, "detail": detail, "testedAt": datetime.now(timezone.utc).isoformat()}
    _tool_use_cache[_tool_use_key(model, target)] = result
    await save_cache()
    return result


def _response_text(res: Any) -> str:
    try:
        return str(getattr(res, "text", "") or "")[:400].lower()
    except Exception:  # noqa: BLE001
        return ""


async def _probe_tools(model: str) -> bool | None:
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S) as client:
            res = await client.post(
                f"{ollama_base_url()}/api/chat",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Say OK"}],
                    "stream": False,
                    "tools": [_PROBE_TOOL],
                },
            )
        if res.status_code == 404:
            return None  # model not installed — unknown, use the name fallback
        if res.status_code >= 400:
            return False  # exists but refuses tool definitions
        data = res.json()
        return data.get("message", {}).get("content") is not None
    except Exception:  # noqa: BLE001
        return None  # probe failed — caller uses fallback


async def _probe_thinking(model: str) -> bool | None:
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S) as client:
            res = await client.post(
                f"{ollama_base_url()}/api/chat",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "What is 2+2?"}],
                    "stream": False,
                    "think": True,
                },
            )
        if res.status_code >= 400:
            # `<model> does not support thinking` is a DEFINITIVE no (the model's
            # template has no thinking support) and must beat the name heuristic
            # below — letting the name win is how qwen2.5-coder ended up cached
            # as thinking-capable while Ollama refused every `think` request.
            if "support thinking" in _response_text(res):
                return False
            return None  # some other error — unknown, use the name fallback
        data = res.json()
        msg = data.get("message", {})
        if msg.get("thinking") or msg.get("reasoning"):
            return True
        # 200 with no thinking field: the model may still think via <think> tags,
        # which the field check cannot see — unknown, not a no.
        return None
    except Exception:  # noqa: BLE001
        return None


async def _probe_vision(model: str) -> bool | None:
    """True when the model accepts image inputs. Sends a 1x1 red PNG and asks
    what color dominates. Vision models answer about the image; text-only
    models either error (Ollama rejects images for non-multimodal models) or
    answer without seeing any color. Returns None when Ollama is unreachable."""
    # 1x1 fully-red PNG, base64
    red_dot = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAE/AF/"
        "mAHDLwAAAABJRU5ErkJggg=="
    )
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S) as client:
            res = await client.post(
                f"{ollama_base_url()}/api/chat",
                json={
                    "model": model,
                    "messages": [{
                        "role": "user",
                        "content": "What is the dominant color of this image? Answer with a single word.",
                        "images": [red_dot],
                    }],
                    "stream": False,
                },
            )
        if res.status_code == 404:
            return None  # model not installed — unknown, use name fallback
        if res.status_code >= 400:
            return False  # model exists but rejected the image — not vision
        text = str(res.json().get("message", {}).get("content") or "").lower()
        return "red" in text
    except Exception:  # noqa: BLE001
        return None  # probe failed — caller uses fallback


FALLBACK_TOOL_MODELS = [
    "qwen3", "qwen2.5", "qwen2.5-coder", "llama3.1", "llama3.2", "llama3.3",
    "mistral", "mixtral", "gemma3", "gemma4", "phi4", "phi-4", "gpt-oss",
    "command-r", "aya-expanse", "minicpm-v", "nemotron", "molmo",
    "minimax", "deepseek", "glm", "internlm",
]

# NOTE: no bare "qwen" here — it matched qwen2.5/qwen2.5-coder, which have no
# thinking support at all, so every one of their turns was sent `think: true`
# and died with a 400. Only real thinking families belong in this list.
# gemma4 is listed even though gemma2/gemma3 are not: it is the first Gemma with
# a thinking mode, and it is usually used from Ollama Cloud, which the local
# probe cannot inspect (the probe 404s, so the name heuristic decides).
FALLBACK_THINKING_MODELS = [
    "qwen3", "qwq", "deepseek-r1", "magpie", "kimi", "glm", "internlm",
    "gemma4",
]


def _fallback_vision(model: str) -> bool:
    """Name-based vision detection — Ollama vision models ship a text+vision
    projector under these family names. Cheap and offline; the probe below
    is the authoritative check."""
    lower = model.lower()
    families = (
        "llava", "minicpm-v", "moondream", "bakllava", "llama3.2-vision",
        "granite3.1-vision", "qwen2.5vl", "qwen2-vl", "qwen2vl", "qwen3-vl",
        "qwen-vl", "gemma3", "gemma4", "pixtral", "mistral-small3.1", "glm-4v", "molmo",
    )
    return any(f in lower for f in families)


def _fallback_tools(model: str) -> bool:
    lower = model.lower()
    return any(m in lower for m in FALLBACK_TOOL_MODELS)


def _fallback_thinking(model: str) -> bool:
    lower = model.lower()
    return any(m in lower for m in FALLBACK_THINKING_MODELS)


async def get_model_capabilities(model: str) -> dict[str, bool | None]:
    if uses_kasalix_engine():
        try:
            entry = next((item for item in await kasalix_client.get_models() if item["name"] == model), {})
        except (kasalix_client.EngineError, ValueError):
            entry = {}
        # Modalities describe the model family. supportsImages also checks that
        # its vision projector is available on this Engine installation.
        return {"thinking": entry.get("supportsThinking"), "tools": False, "vision": entry.get("supportsImages") is True}
    cached = _caps_cache.get(model)
    if cached:
        return cached

    existing = _inflight.get(model)
    if existing is not None and not existing.done():
        return await existing

    async def _do_probe() -> dict[str, bool]:
        log_info(f"[capabilities] Probing model: {model}")
        # Both probes hit the same model — run them concurrently (on a cold
        # model each probe pays the model load; serial = double that).
        probe_tools_res, probe_thinking_res = await asyncio.gather(
            _probe_tools(model), _probe_thinking(model)
        )
        tools = probe_tools_res if probe_tools_res is not None else _fallback_tools(model)
        # A definitive probe result wins over the name heuristic in BOTH
        # directions. The heuristic only fills the gaps where the probe could not
        # tell (Ollama unreachable, or thinking that arrives as <think> tags).
        if probe_thinking_res is False:
            thinking = False
        else:
            thinking = probe_thinking_res is True or _fallback_thinking(model)
        vision = await _probe_vision(model)
        if vision is None:
            vision = _fallback_vision(model)

        log_info(f"[capabilities] {model}: tools={tools}, thinking={thinking}, vision={vision}")
        cache_entry = {"tools": tools, "thinking": thinking, "vision": vision}
        _caps_cache[model] = cache_entry
        await save_cache()
        return cache_entry

    task = asyncio.ensure_future(_do_probe())
    _inflight[model] = task
    try:
        return await task
    finally:
        _inflight.pop(model, None)


def _pad_entry(model: str, entry: dict[str, bool]) -> dict[str, bool]:
    """Cache entries must always carry all three flags (load_cache skips ones
    that do not), so a partial update is padded from the name heuristics."""
    out = dict(entry)
    out.setdefault("tools", _fallback_tools(model))
    out.setdefault("thinking", _fallback_thinking(model))
    out.setdefault("vision", _fallback_vision(model))
    return out


async def mark_tools_unsupported(model: str) -> None:
    """Learn from a REAL request: Ollama refused the tool definitions, so stop
    sending them. Keeps the capability cache self-correcting when a probe was
    wrong, skipped, or never ran for this model."""
    entry = _caps_cache.get(model) or {}
    if entry.get("tools") is False:
        return
    _caps_cache[model] = _pad_entry(model, {**entry, "tools": False})
    await save_cache()


async def mark_thinking_unsupported(model: str) -> None:
    """Same idea for thinking: the model rejected `think`, so never send it."""
    entry = _caps_cache.get(model) or {}
    if entry.get("thinking") is False:
        return
    _caps_cache[model] = _pad_entry(model, {**entry, "thinking": False})
    await save_cache()


async def _kasalix_thinking(model: str) -> bool | None:
    try:
        return await kasalix_client.supports_thinking(model)
    except (kasalix_client.EngineError, ValueError):
        return None


async def supports_thinking_fast(model: str) -> bool | None:
    """Cached or name-fallback only — NEVER blocks on a probe. Used by
    /api/models so listing models stays instant; a background probe fills
    the cache for next time."""
    if uses_kasalix_engine():
        return await _kasalix_thinking(model)
    await load_cache()
    cached = _caps_cache.get(model)
    if cached:
        return cached["thinking"]
    asyncio.ensure_future(get_model_capabilities(model))
    return _fallback_thinking(model)


async def supports_tools(model: str) -> bool:
    try:
        return bool((await get_model_capabilities(model))["tools"])
    except Exception:  # noqa: BLE001
        return _fallback_tools(model)


async def supports_thinking(model: str) -> bool | None:
    if uses_kasalix_engine():
        return await _kasalix_thinking(model)
    try:
        return (await get_model_capabilities(model))["thinking"]
    except Exception:  # noqa: BLE001
        return _fallback_thinking(model)


async def probe_all_models() -> None:
    """Probe all installed models at startup (non-blocking background task)."""
    try:
        await load_cache()
        async with httpx.AsyncClient(timeout=10) as client:
            res = await client.get(f"{ollama_base_url()}/api/tags")
        if res.status_code >= 400:
            return
        models = res.json().get("models") or []
        uncached = [m for m in models if m.get("name") not in _caps_cache]
        if not uncached:
            log_info(f"[capabilities] All {len(models)} models already cached — skipping probe")
            return
        log_info(f"[capabilities] {len(uncached)} new model(s) to probe ({len(_caps_cache)} cached)...")
        # Probe in batches to avoid overwhelming Ollama
        BATCH = 3
        for i in range(0, len(uncached), BATCH):
            await asyncio.gather(
                *(get_model_capabilities(m["name"]) for m in uncached[i : i + BATCH]),
                return_exceptions=True,
            )
        log_info(f"[capabilities] Probe complete — {len(_caps_cache)} models total")
    except Exception as e:  # noqa: BLE001
        log_error("[capabilities] Startup probe failed:", e)


async def clear_capabilities_cache() -> None:
    _caps_cache.clear()
    try:
        os.remove(_cache_file())
    except FileNotFoundError:
        pass
