import asyncio
import json

import httpx
import pytest

from app import kasalix_client
from app.model_assignments import get_kasalix_assignments
from app.ollama_client import StreamOptions, stream_chat_with_tools


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setenv("KASALIX_LOCAL_ENGINE", "kasalix")
    monkeypatch.delenv("KASALIX_ENGINE_URL", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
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
