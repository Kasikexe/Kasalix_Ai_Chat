import asyncio
import json

import httpx
import pytest

from app import agent, capabilities, kasalix_client
from app.model_assignments import get_kasalix_assignments
from app.ollama_client import StreamOptions, stream_chat_with_tools
from app.routes.models import list_models


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setattr(kasalix_client, "_admission", asyncio.Lock())
    monkeypatch.setattr(kasalix_client, "_reserved", {})
    monkeypatch.setattr(kasalix_client, "_poll_interval", 0.005)
    monkeypatch.setenv("KASALIX_LOCAL_ENGINE", "kasalix")
    monkeypatch.delenv("KASALIX_ENGINE_URL", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("KASALIX_ENGINE_CONTEXT", raising=False)
    monkeypatch.delenv("KASALIX_SERVER_GUI_SETTINGS", raising=False)
    monkeypatch.delenv("KASALIX_ENGINE_MODEL_SETTINGS", raising=False)
    descriptor = tmp_path / "KasalixAiEngine" / "connection.json"
    descriptor.parent.mkdir()
    descriptor.write_text(json.dumps({"apiVersion": 1, "instanceId": "engine-a", "baseUrl": "http://127.0.0.1:18087"}))
    return descriptor


def mock_engine(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def client(**options):
        assert options["trust_env"] is False
        return real_client(transport=httpx.MockTransport(handler), **options)

    monkeypatch.setattr(kasalix_client.httpx, "AsyncClient", client)


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_parallel", [True, False])
async def test_reply_slots_share_model_and_stop_only_the_target(engine, monkeypatch, tmp_path, supports_parallel):
    settings = tmp_path / "gui-settings.json"
    settings.write_text(json.dumps({"engineParallelRequests": 2}))
    monkeypatch.setenv("KASALIX_SERVER_GUI_SETTINGS", str(settings))
    model = {"id": "shared.gguf"}
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "idle", "model": None}
    if supports_parallel:
        state["parallelRequests"] = 1
    expected_slots = 2 if supports_parallel else 1
    selections = []
    sent = {}
    active = set()
    stopped = []
    labels = ["first", "second", "cancelled", "last"]
    entered = {label: asyncio.Event() for label in labels}
    release = {label: asyncio.Event() for label in labels}
    signals = {label: asyncio.Event() for label in labels}

    async def handle(request):
        if request.url.path == "/api/status":
            counts = {"activeRequests": len(active)} if supports_parallel else {}
            return httpx.Response(200, json={**state, **counts, "generating": bool(active)})
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        body = json.loads(request.content)
        if request.url.path == "/api/model":
            assert not active
            selections.append(body)
            assert body.get("parallelRequests") == (2 if supports_parallel else None)
            state.update({**body, "model": model, "phase": "ready", "activeContext": body["context"]})
            return httpx.Response(202, json=state)
        if request.url.path == "/api/stop":
            stopped.append(body["id"])
            return httpx.Response(200, json={"ok": True})

        assert request.url.path == "/v1/chat/completions"
        label = body["conversationId"]
        sent[label] = body["requestId"]
        active.add(label)
        assert len(active) <= expected_slots
        entered[label].set()
        try:
            # Delay HTTP headers, as the real Engine can do before prompt processing.
            await release[label].wait()
        finally:
            active.remove(label)
        data = {"choices": [{"delta": {"content": label}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")

    mock_engine(monkeypatch, handle)
    tasks = {}

    def start(label):
        tasks[label] = asyncio.create_task(kasalix_client.generate(
            model["id"], [{"role": "user", "content": "Hello"}], None,
            StreamOptions(signal=signals[label], conversation_id=label), 4096,
        ))

    try:
        start("first")
        await asyncio.wait_for(entered["first"].wait(), 2)
        if supports_parallel:
            start("second")
            await asyncio.wait_for(entered["second"].wait(), 2)
        start("cancelled")
        await asyncio.sleep(.035)
        assert not entered["cancelled"].is_set()
        signals["cancelled"].set()
        await asyncio.wait_for(tasks["cancelled"], 2)
        assert not stopped
        start("last")
        await asyncio.sleep(.025)
        assert not entered["last"].is_set()
        signals["first"].set()
        await asyncio.wait_for(tasks["first"], 2)
        assert stopped == [sent["first"]]
        await asyncio.wait_for(entered["last"].wait(), 2)
        if supports_parallel:
            assert "second" in active
            release["second"].set()
            assert (await asyncio.wait_for(tasks["second"], 2))["content"] == "second"
        release["last"].set()
        assert (await asyncio.wait_for(tasks["last"], 2))["content"] == "last"
        assert len(set(sent.values())) == expected_slots + 1 and len(selections) == 1
    finally:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_changed_slot_limit_waits_for_active_reply_and_retries_capacity_conflict(engine, monkeypatch, tmp_path):
    settings = tmp_path / "gui-settings.json"
    settings.write_text(json.dumps({"engineParallelRequests": 2}))
    monkeypatch.setenv("KASALIX_SERVER_GUI_SETTINGS", str(settings))
    model = {"id": "shared.gguf"}
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": model,
             "context": 4096, "activeContext": 4096, "parallelRequests": 2}
    release = asyncio.Event()
    first_started = asyncio.Event()
    external_statuses = 0
    attempts = []
    selections = []

    async def handle(request):
        nonlocal external_statuses
        if request.url.path == "/api/status":
            occupied = int(first_started.is_set() and not release.is_set()) + int(external_statuses > 0)
            external_statuses = max(0, external_statuses - 1)
            return httpx.Response(200, json={**state, "activeRequests": occupied, "generating": bool(occupied)})
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        body = json.loads(request.content)
        if request.url.path == "/api/model":
            assert release.is_set()
            selections.append(body)
            state["parallelRequests"] = body["parallelRequests"]
            return httpx.Response(202, json=state)
        assert request.url.path == "/v1/chat/completions"
        if body["conversationId"] == "first":
            first_started.set()
            await release.wait()
        else:
            attempts.append(body["requestId"])
            if len(attempts) == 1:
                # The desktop Engine took the slot between status and submission.
                external_statuses = 5
                return httpx.Response(409, json={"error": "All reply slots are in use."})
            assert external_statuses == 0
        return httpx.Response(200, text="data: [DONE]\n\n")

    mock_engine(monkeypatch, handle)
    messages = [{"role": "user", "content": "Hello"}]
    first = asyncio.create_task(kasalix_client.generate(model["id"], messages, None, StreamOptions(conversation_id="first"), 4096))
    second = None
    try:
        await asyncio.wait_for(first_started.wait(), 2)
        settings.write_text(json.dumps({"engineParallelRequests": 1}))
        second = asyncio.create_task(kasalix_client.generate(model["id"], messages, None, StreamOptions(conversation_id="second"), 4096))
        await asyncio.sleep(.035)
        assert not selections and not attempts
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert [selection["parallelRequests"] for selection in selections] == [1]
        assert len(attempts) == 2 and attempts[0] == attempts[1]
    finally:
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_saved_model_profiles_apply_independently_and_can_be_reset(engine, monkeypatch, tmp_path):
    profile_file = tmp_path / "engine-model-settings.json"
    monkeypatch.setenv("KASALIX_ENGINE_MODEL_SETTINGS", str(profile_file))
    a = {"id": "a.gguf", "maxContext": 32768, "supportsMtp": True, "supportsImages": True,
         "supportsEditDraft": True, "tuningOptions": ["threads", "flashAttention"]}
    b = {"id": "b.gguf", "tuningOptions": ["threads"]}
    profiles = {
        a["id"]: {"context": 8192, "mtp": True, "vision": False, "tuning": {"threads": 12, "flashAttention": "off"},
                  "temperature": 0, "top_p": 0.6, "cache_prompt": False},
        b["id"]: {"tuning": {"threads": 4}},
    }
    profile_file.write_text(json.dumps(profiles))
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "idle", "model": None, "defaultEditDraft": True}
    selections = []
    requests = []

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=state)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [a, b]})
        body = json.loads(request.content)
        if request.url.path == "/api/model":
            selections.append(body)
            state.update({**body, "model": a if body["model"] == a["id"] else b,
                          "phase": "ready", "activeContext": body["context"]})
            return httpx.Response(202, json=state)
        assert request.url.path == "/v1/chat/completions" and state["phase"] == "ready"
        requests.append(body)
        return httpx.Response(200, text="data: [DONE]\n\n")

    mock_engine(monkeypatch, handle)
    messages = [{"role": "user", "content": "Hello"}]
    opts = StreamOptions(temperature=0.7, top_p=0.9)
    assert await kasalix_client.context_window(a["id"], 4096) == 8192
    assert (await kasalix_client.get_models())[0]["supportsImages"] is False
    await kasalix_client.generate(a["id"], messages, None, opts, 4096)
    await kasalix_client.generate(b["id"], messages, None, opts, 4096)
    await kasalix_client.generate(a["id"], messages, None, opts, 4096)
    await kasalix_client.generate(a["id"], messages, None, opts, 4096)
    profiles[a["id"]] = {"tuning": {}}
    profile_file.write_text(json.dumps(profiles))
    await kasalix_client.generate(a["id"], messages, None, opts, 4096)

    assert selections == [
        {"model": a["id"], "context": 8192, "vision": False, "mtp": True, "editDraft": False,
         "tuning": {"threads": 12, "flashAttention": "off"}},
        {"model": b["id"], "context": 4096, "vision": False, "editDraft": False, "tuning": {"threads": 4}},
        {"model": a["id"], "context": 8192, "vision": False, "mtp": True, "editDraft": False,
         "tuning": {"threads": 12, "flashAttention": "off"}},
        {"model": a["id"], "context": 4096, "vision": False, "mtp": False, "editDraft": True, "tuning": {}},
    ]
    assert [(body["temperature"], body["top_p"], body["cache_prompt"]) for body in requests] == [
        (0, 0.6, False), (0.7, 0.9, True), (0, 0.6, False), (0, 0.6, False), (0.7, 0.9, True),
    ]
    assert await kasalix_client.context_window(a["id"], 4096) == 4096


@pytest.mark.asyncio
@pytest.mark.parametrize(("client_limit", "server_limit", "active_context"), [
    (None, None, 4096),
    (3000, 512, 1024),
])
async def test_stream_uses_native_output_limit_and_preserves_finish_reason(engine, monkeypatch, client_limit,
                                                                           server_limit, active_context):
    monkeypatch.setenv("KASALIX_ENGINE_MAX_OUTPUT_TOKENS", str(server_limit or 0))
    calls = []
    model = {"id": "nested/Model.gguf", "label": "Model", "bytes": 10, "supportsImages": False}
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "idle", "model": None}

    def handle(request):
        assert request.headers["host"] == "127.0.0.1:18087"
        assert "origin" not in request.headers and "authorization" not in request.headers
        calls.append(request.url.path)
        if request.url.path == "/api/status":
            return httpx.Response(200, json=state)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model, {"id": "bad", "error": "Unavailable"}]})
        body = json.loads(request.content)
        if request.url.path == "/api/model":
            assert body == {"model": model["id"], "context": 4096, "vision": False}
            state.update(phase="ready", model=model, context=4096, activeContext=active_context)
            return httpx.Response(202, json=state)
        assert request.url.path == "/v1/chat/completions"
        assert len(body["requestId"]) == 32 and body["model"] == model["id"]
        assert body["messages"] == [
            {"role": "system", "content": "Workspace context\n\nAgent rules\n\nNext action reminder"},
            {"role": "user", "content": "First turn"},
            {"role": "assistant", "content": "Previous reply"},
            {"role": "user", "content": "Follow-up"},
        ]
        assert "max_tokens" not in body and "max_completion_tokens" not in body
        assert body["temperature"] == 0.2
        assert "tools" not in body and body["chat_template_kwargs"]["enable_thinking"]
        stream = (
            'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"length"}],'
            '"timings":{"predicted_n":20,"predicted_ms":1000}}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, content=stream)

    mock_engine(monkeypatch, handle)
    models = await kasalix_client.get_models()
    assert [(item["name"], item["label"], item["size"]) for item in models] == [(model["id"], "Model", 10)]
    assignments = await get_kasalix_assignments({"modelAssignments": {"chat": "ollama-only"}})
    assert assignments["chat"] == model["id"] and assignments["vision"] == ""
    chunks, thinking = [], []
    opts = StreamOptions(temperature=0.2, max_tokens=client_limit, think=True, on_thinking=thinking.append,
                         api_key="cloud-secret", base_url="https://example.invalid")
    messages = [
        {"role": "system", "content": "Workspace context"},
        {"role": "system", "content": "Agent rules"},
        {"role": "user", "content": "First turn"},
        {"role": "assistant", "content": "Previous reply"},
        {"role": "user", "content": "Follow-up"},
        {"role": "system", "content": "Next action reminder"},
    ]
    result = await stream_chat_with_tools(model["id"], messages, [{"type": "function"}], chunks.append, opts)
    assert chunks == ["answer"] and thinking == ["thinking"]
    assert messages[-1] == {"role": "system", "content": "Next action reminder"}
    assert result["finishReason"] == "length" and result["tokensPerSecond"] == 20
    assert calls[-1] == "/v1/chat/completions"


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "limit", "expected"), [
    (262_144, 1_048_576, 262_144),
    (1_048_576, 1_048_576, 1_048_576),
    (2_097_152, 2_097_152, 1_048_576),
    (1_048_576, 262_144, 262_144),
    (1_048_576, None, 131_072),
])
async def test_context_respects_the_selected_model_limit(engine, monkeypatch, configured, limit, expected):
    monkeypatch.setenv("KASALIX_ENGINE_CONTEXT", str(configured))
    model = {"id": "test.gguf", "supportsThinking": False}
    if limit is not None:
        model["maxContext"] = limit
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "idle", "model": None}
    loads = []

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=state)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        if request.url.path == "/api/model":
            loads.append(json.loads(request.content))
            state.update(phase="ready", model=model, context=expected, activeContext=min(expected, 262_144))
            return httpx.Response(202, json=state)
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, content='data: [DONE]\n\n')

    mock_engine(monkeypatch, handle)
    assert await kasalix_client.context_window(model["id"], min(configured, 1_048_576)) == expected
    for _ in range(2):
        await stream_chat_with_tools(model["id"], [{"role": "user", "content": "Hello"}], [], lambda _: None)
    assert await kasalix_client.context_window(model["id"], min(configured, 1_048_576)) == min(expected, 262_144)
    assert loads == [{"model": model["id"], "context": expected, "vision": False}]


@pytest.mark.asyncio
async def test_mtp_preference_follows_model_support_and_changes_between_requests(engine, monkeypatch, tmp_path):
    gui_settings = tmp_path / "gui-settings.json"
    monkeypatch.setenv("KASALIX_SERVER_GUI_SETTINGS", str(gui_settings))
    compatible = {"id": "mtp.gguf", "supportsMtp": True, "supportsImages": True}
    unsupported = {"id": "plain.gguf", "supportsMtp": False}
    legacy = {"id": "legacy.gguf"}
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": compatible,
             "context": 4096, "vision": True, "mtp": False}
    loads = []

    def handle(request):
        if request.url.path == "/api/status":
            response = httpx.Response(200, json=state)
            if state["phase"] == "loading":
                state["phase"] = "ready"
            return response
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [compatible, unsupported, legacy]})
        if request.url.path == "/api/model":
            body = json.loads(request.content)
            loads.append(body)
            state.update(phase="loading", model={"id": body["model"]}, vision=body["vision"], mtp=body.get("mtp", False))
            return httpx.Response(202, json=state)
        assert request.url.path == "/v1/chat/completions" and state["phase"] == "ready"
        return httpx.Response(200, content='data: [DONE]\n\n')

    mock_engine(monkeypatch, handle)
    messages = [{"role": "user", "content": "Hi"}]
    gui_settings.write_text('{"engineUseMtp":true}', encoding="utf-8")
    await stream_chat_with_tools(compatible["id"], messages, [], lambda _: None)
    await stream_chat_with_tools(compatible["id"], messages, [], lambda _: None)
    gui_settings.write_text('{"engineUseMtp":false}', encoding="utf-8")
    await stream_chat_with_tools(compatible["id"], messages, [], lambda _: None)
    gui_settings.write_text('{"engineUseMtp":true}', encoding="utf-8")
    await stream_chat_with_tools(unsupported["id"], messages, [], lambda _: None)
    await stream_chat_with_tools(legacy["id"], messages, [], lambda _: None)
    await stream_chat_with_tools(compatible["id"], messages, [], lambda _: None)
    assert loads == [
        {"model": compatible["id"], "context": 4096, "vision": True, "mtp": True},
        {"model": compatible["id"], "context": 4096, "vision": True, "mtp": False},
        {"model": unsupported["id"], "context": 4096, "vision": False},
        {"model": legacy["id"], "context": 4096, "vision": False},
        {"model": compatible["id"], "context": 4096, "vision": False, "mtp": True},
    ]


def test_mtp_preference_respects_edit_draft(engine, monkeypatch, tmp_path):
    gui_settings = tmp_path / "gui-settings.json"
    monkeypatch.setenv("KASALIX_SERVER_GUI_SETTINGS", str(gui_settings))
    gui_settings.write_text('{"engineUseMtp":true}', encoding="utf-8")
    model = {"id": "both.gguf", "supportsMtp": True, "supportsEditDraft": True}
    assert kasalix_client._preferred_mtp(model, {"defaultEditDraft": True}) is False
    assert kasalix_client._preferred_mtp(model, {"model": model, "editDraft": True}) is False
    assert kasalix_client._preferred_mtp(model, {"model": model, "editDraft": False, "defaultEditDraft": True}) is True


@pytest.mark.asyncio
async def test_reasoning_efforts_are_model_specific_and_sent_per_request(engine, monkeypatch):
    model = {"id": "coder.gguf", "supportsThinking": True,
             "reasoningEfforts": ["off", "fast", "deep"],
             "reasoningEffortLabels": {"off": "Off", "fast": "Fast", "deep": "Deep"}}
    status = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready",
              "model": model, "context": 4096, "activeContext": 4096}
    requests = []

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=status)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        assert request.url.path == "/v1/chat/completions"
        requests.append(json.loads(request.content))
        return httpx.Response(200, content='data: [DONE]\n\n')

    mock_engine(monkeypatch, handle)
    listed = (await list_models())["models"][0]
    assert listed["reasoningEfforts"] == model["reasoningEfforts"]
    assert listed["reasoningEffortLabels"] == model["reasoningEffortLabels"]
    messages = [{"role": "user", "content": "Hi"}]
    await asyncio.gather(*(
        kasalix_client.generate(model["id"], messages, None, StreamOptions(think=True, reasoning_effort=effort), 4096)
        for effort in ("fast", "off", "unavailable")
    ))
    assert [body.get("reasoning_effort") for body in requests] == ["fast", "off", None]
    assert all("chat_template_kwargs" not in body for body in requests[:2])
    assert requests[2]["chat_template_kwargs"] == {"enable_thinking": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["matched", "foreign-conversation", "foreign-request", "incomplete"])
async def test_usage_requires_the_matching_completed_engine_stream(engine, monkeypatch, outcome):
    model = {"id": "model.gguf"}
    status = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": model,
              "context": 4096, "activeContext": 4096}
    usage = {"contextUsage": {"usedTokens": 1232, "limitTokens": 4096, "promptTokens": 1200, "generatedTokens": 32},
             "promptCache": {"cachedTokens": 0, "uncachedTokens": 1200, "hitRate": 0}}

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=status)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["conversationId"] == "scoped-id" and body["cache_prompt"] is True
        event = {**usage, "choices": [],
                 "requestId": "other" if outcome == "foreign-request" else body["requestId"],
                 "conversationId": "other" if outcome == "foreign-conversation" else body["conversationId"]}
        done = 'data: [DONE]\n\n' if outcome != "incomplete" else ""
        return httpx.Response(200, content=f"data: {json.dumps(event)}\n\n{done}")

    mock_engine(monkeypatch, handle)
    seen = []
    options = StreamOptions(conversation_id="scoped-id", on_usage=lambda usage, _completed: seen.append(usage))
    messages = [{"role": "user", "content": "Hi"}]
    if outcome == "incomplete":
        with pytest.raises(kasalix_client.EngineError, match="before it finished"):
            await kasalix_client.generate(model["id"], messages, None, options, 4096)
    else:
        await kasalix_client.generate(model["id"], messages, None, options, 4096)
    assert seen == ([None, usage] if outcome == "matched" else [None])


@pytest.mark.asyncio
async def test_usage_progress_reports_cached_prompt_and_generated_tokens_before_done(engine, monkeypatch):
    model = {"id": "model.gguf"}
    status = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": model,
              "context": 4096, "activeContext": 4096}
    seen = []
    clock = 0.0
    monkeypatch.setattr(kasalix_client, "monotonic", lambda: clock)

    class ProgressStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal clock
            def sse(event):
                return f"data: {json.dumps(event)}\n\n".encode()

            yield sse({"choices": [], "prompt_progress": {"total": 1200, "cache": 960, "processed": 1100, "time_ms": 4}})
            assert [(usage["contextUsage"]["usedTokens"], completed) for usage, completed in seen[1:]] == [(1200, False)]
            timing = {"cache_n": 960, "prompt_n": 240, "predicted_n": 10}
            clock += 0.1
            yield sse({"choices": [], "timings": timing})
            assert len(seen) == 2
            clock += 1
            yield sse({"choices": [], "timings": {**timing, "predicted_n": 30}})
            assert seen[-1][0]["contextUsage"]["usedTokens"] == 1230
            yield b"data: [DONE]\n\n"

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=status)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["return_progress"] is True and body["timings_per_token"] is True
        return httpx.Response(200, stream=ProgressStream())

    mock_engine(monkeypatch, handle)
    await kasalix_client.generate(model["id"], [{"role": "user", "content": "Hi"}], None,
        StreamOptions(conversation_id="scoped-id", on_usage=lambda usage, completed: seen.append((usage, completed))), 4096)
    assert seen[0] == (None, True)
    assert [completed for _, completed in seen[1:]] == [False, False]
    assert all(usage["promptCache"]["hitRate"] == 0.8 for usage, _ in seen[1:])


@pytest.mark.asyncio
async def test_models_use_reported_thinking_capability_without_starting_a_probe(engine, monkeypatch):
    models = [
        {"id": "MiniCPM-V-4.7.gguf", "supportsThinking": True},
        {"id": "qwen3.gguf", "supportsThinking": False},
        {"id": "old.gguf"},
    ]

    def handle(request):
        assert request.method == "GET"
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"apiVersion": 1, "instanceId": "engine-a"})
        assert request.url.path == "/api/models"
        return httpx.Response(200, json={"models": models})

    mock_engine(monkeypatch, handle)
    response = await list_models()
    assert {model["name"]: model["supportsThinking"] for model in response["models"]} == {
        "MiniCPM-V-4.7.gguf": True, "qwen3.gguf": False, "old.gguf": None,
    }
    assert await capabilities.supports_thinking("MiniCPM-V-4.7.gguf") is True
    assert await capabilities.supports_thinking("qwen3.gguf") is False
    assert await capabilities.supports_thinking("old.gguf") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_images", [True, False])
async def test_koding_sends_browser_screenshot_when_engine_model_accepts_images(engine, monkeypatch, tmp_path, supports_images):
    model = {"id": "Qwen4-35B-A3B.gguf", "supportsThinking": True, "supportsImages": supports_images,
             "modalities": {"input": ["text", "image"], "output": ["text"]}}
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": model,
             "context": 4096, "activeContext": 4096, "vision": False}
    png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAE/AF/fZq+yAAAAABJRU5ErkJggg=="
    generations = []
    loads = []

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=state)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        body = json.loads(request.content)
        if request.url.path == "/api/model":
            loads.append(body)
            state["vision"] = body["vision"]
            return httpx.Response(202, json=state)
        assert request.url.path == "/v1/chat/completions"
        generations.append(body["messages"])
        action = ({"action": "tool", "tool": "browser", "args": {"operation": "screenshot"}} if len(generations) == 1
                  else {"action": "final", "message": "Here is my visual verification result."})
        event = {"choices": [{"delta": {"content": json.dumps(action)}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")

    def browser_action(request):
        assert request["args"] == {"operation": "screenshot"}
        assert agent.resolve_browser_action(request["key"], "owner", {"ok": True, "output": "Captured.", "imageData": png})

    mock_engine(monkeypatch, handle)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    answer = await agent.run_agent_loop({"model": model["id"], "workspacePath": str(workspace), "autoApply": True,
        "userId": "owner", "messages": [{"role": "user", "content": "Check how the village renders."}],
        "callbacks": {"onBrowserAction": browser_action}})
    assert answer == "Here is my visual verification result."
    screenshot_result = generations[1][-1]["content"]
    if supports_images:
        assert loads == [{"model": model["id"], "context": 4096, "vision": True}]
        assert screenshot_result[-1] == {"type": "image_url", "image_url": {"url": png}}
    else:
        assert loads == []
        assert isinstance(screenshot_result, str) and "image input is unavailable" in screenshot_result


@pytest.mark.asyncio
@pytest.mark.parametrize(("reported", "probe_status", "probe_result", "request_thinking", "expected"), [
    (True, None, None, True, True),
    (False, None, None, True, None),
    (None, 200, True, True, True),
    (None, 200, False, True, None),
    (None, 200, None, True, False),
    (None, 409, None, True, False),
    (None, 502, None, True, False),
    (None, None, None, False, False),
])
async def test_unknown_thinking_is_probed_only_after_selection(engine, monkeypatch, reported, probe_status, probe_result,
                                                               request_thinking, expected):
    model = {"id": "model.gguf", "supportsThinking": reported}
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "idle", "model": None}
    posts = []

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=state)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        posts.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path == "/api/model":
            state.update(phase="ready", model=model, context=4096, activeContext=4096)
            return httpx.Response(202, json=state)
        if request.url.path == "/api/models/thinking":
            assert state["phase"] == "ready" and body == {"model": model["id"]}
            assert probe_status is not None
            return httpx.Response(probe_status, json={"model": model["id"], "supportsThinking": probe_result})
        assert request.url.path == "/v1/chat/completions"
        assert (body.get("chat_template_kwargs") or {}).get("enable_thinking") is expected
        return httpx.Response(200, content="data: [DONE]\n\n")

    mock_engine(monkeypatch, handle)
    await kasalix_client.generate(model["id"], [{"role": "user", "content": "Hi"}], None,
                                  StreamOptions(think=request_thinking), 4096)
    assert posts == ["/api/model", *(["/api/models/thinking"] if probe_status else []), "/v1/chat/completions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_schema", [False, True])
async def test_koding_reads_a_file_and_continues_through_kasalix(engine, monkeypatch, tmp_path, reject_schema):
    model = {"id": "model.gguf", "reasoningEfforts": ["off", "low"]}
    ready = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": model,
             "context": 4096, "activeContext": 4096}
    (tmp_path / "sample.txt").write_text("Fixture contents", encoding="utf-8")
    formats = []
    tool_results = []

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=ready)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["reasoning_effort"] == "low"
        response_format = body.get("response_format")
        formats.append(response_format)
        if len(formats) == 1:
            assert response_format["type"] == "json_schema"
            schema = response_format["json_schema"]["schema"]
            read_args = next(branch["properties"]["args"] for branch in schema["oneOf"]
                             if branch["properties"].get("tool", {}).get("const") == "read_file")
            assert read_args["required"] == ["path"] and not read_args["additionalProperties"]
            if reject_schema:
                return httpx.Response(400, json={"error": {"message": "Unsupported JSON schema format"}})
        else:
            assert bool(response_format) is not reject_schema
        if not tool_results:
            reply = {"tool": "read_file", "args": {"path": "sample.txt"}}
            if response_format:
                reply["action"] = "tool"
            finish = "length" if response_format else "stop"
        else:
            assert any("Fixture contents" in message["content"] for message in body["messages"])
            reply = {"action": "final", "message": "I read the sample file."} if response_format else "I read the sample file."
            finish = "stop"
        content = json.dumps(reply) if isinstance(reply, dict) else reply
        event = json.dumps({"choices": [{"delta": {"content": content}, "finish_reason": finish}]})
        return httpx.Response(200, content=f"data: {event}\n\ndata: [DONE]\n\n")

    mock_engine(monkeypatch, handle)
    answer = await agent.run_agent_loop({"model": model["id"], "workspacePath": str(tmp_path), "autoApply": True,
        "reasoning_effort": "low",
        "messages": [{"role": "user", "content": "Read sample.txt and tell me what it contains."}],
        "callbacks": {"onToolResult": tool_results.append}})
    assert len(tool_results) == 1 and tool_results[0]["ok"]
    assert len(formats) == (3 if reject_schema else 2)
    assert "I read the sample file." in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("format_failures", [0, 2])
async def test_cutoff_gets_compact_retry_without_running_partial_action(engine, monkeypatch, tmp_path, format_failures):
    model = {"id": "model.gguf"}
    ready = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": model,
             "context": 4096, "activeContext": 4096}
    sequence = []
    tool_results = []
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    destination = workspace / "sample.txt"

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=ready)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [model]})
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        structured = "response_format" in body
        sequence.append((structured, body["chat_template_kwargs"]["enable_thinking"]))
        attempt = len(sequence)
        reason = "stop"
        if attempt <= format_failures:
            reply = "invalid structured action"
        elif attempt == format_failures + 1:
            prefix = '{"action":"tool",' if structured else '{'
            reply = prefix + '"tool":"write_file","args":{"path":"sample.txt","content":"PARTIAL PAYLOAD'
            reason = "length"
        elif attempt == format_failures + 2:
            assert not destination.exists()
            history = json.dumps(body["messages"])
            assert "[TRUNCATED CALL]" in history and "PARTIAL PAYLOAD" not in history
            action = {"tool": "write_file", "args": {"path": "sample.txt", "content": "small\n"}}
            if structured:
                action["action"] = "tool"
            reply = json.dumps(action)
        else:
            assert destination.read_text(encoding="utf-8") == "small\n"
            reply = json.dumps({"action": "final", "message": "I wrote the short file."}) if structured else "I wrote the short file."
        event = json.dumps({"choices": [{"delta": {"content": reply}, "finish_reason": reason}]})
        return httpx.Response(200, content=f"data: {event}\n\ndata: [DONE]\n\n")

    mock_engine(monkeypatch, handle)
    answer = await agent.run_agent_loop({"model": model["id"], "workspacePath": str(workspace), "autoApply": True,
        "think": True, "messages": [{"role": "user", "content": "Create a small sample.txt file."}],
        "callbacks": {"onToolResult": tool_results.append}})
    assert sequence == [(True, True)] * format_failures + [
        (not format_failures, True), (not format_failures, True), (not format_failures, True),
    ]
    assert len(tool_results) == 1 and tool_results[0]["ok"]
    assert "I wrote the short file." in answer


@pytest.mark.asyncio
async def test_stop_matches_request_before_first_token(engine, monkeypatch):
    entered = asyncio.Event()
    signal = asyncio.Event()
    sent, stopped = [], []
    state = {"apiVersion": 1, "instanceId": "engine-a", "phase": "ready", "model": {"id": "model.gguf"},
             "context": 4096, "activeContext": 4096}

    class WaitingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Future()
            yield b""

    def handle(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json=state)
        if request.url.path == "/api/models":
            return httpx.Response(200, json={"models": [state["model"]]})
        body = json.loads(request.content)
        if request.url.path == "/api/stop":
            stopped.append(body["id"])
            return httpx.Response(200, json={"ok": True})
        assert request.url.path == "/v1/chat/completions"
        sent.append(body["requestId"])
        return httpx.Response(200, stream=WaitingStream())

    mock_engine(monkeypatch, handle)
    generation = asyncio.create_task(kasalix_client.generate("model.gguf", [{"role": "user", "content": "Hi"}],
                                                          None, StreamOptions(signal=signal), 4096))
    await asyncio.wait_for(entered.wait(), 2)
    signal.set()
    result = await asyncio.wait_for(generation, 2)
    assert sent and stopped == sent and result["content"] == ""


@pytest.mark.asyncio
async def test_discovery_rejects_stale_instance_and_non_loopback(engine, monkeypatch):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"apiVersion": 1, "instanceId": "new-engine"})

    mock_engine(monkeypatch, handle)
    with pytest.raises(kasalix_client.EngineError, match="restarted"):
        await kasalix_client.get_models()
    assert calls == ["/api/status"]
    monkeypatch.setenv("KASALIX_ENGINE_URL", "http://127.0.0.1:18087@elsewhere.invalid")
    with pytest.raises(kasalix_client.EngineError, match="loopback"):
        await kasalix_client.get_models()
    assert calls == ["/api/status"]
