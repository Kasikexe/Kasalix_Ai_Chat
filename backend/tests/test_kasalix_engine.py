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
    monkeypatch.setenv("KASALIX_LOCAL_ENGINE", "kasalix")
    monkeypatch.delenv("KASALIX_ENGINE_URL", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("KASALIX_ENGINE_CONTEXT", raising=False)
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
@pytest.mark.parametrize(("client_limit", "server_limit", "active_context", "expected_limit"), [
    (3000, None, 1024, 1023),
    (None, None, 4096, 1024),
    (3000, 512, 4096, 512),
    (None, 1600, 4096, 1600),
    (256, 512, 4096, 256),
    (None, 1600, 1024, 1023),
])
async def test_stream_uses_exact_id_and_settings_and_preserves_finish_reason(engine, monkeypatch, client_limit,
                                                                          server_limit, active_context, expected_limit):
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
        assert body["max_tokens"] == expected_limit and body["temperature"] == 0.2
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
    model = {"id": "model.gguf"}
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
            assert not body["chat_template_kwargs"]["enable_thinking"]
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
        (not format_failures, True), (not format_failures, False), (not format_failures, True),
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
