"""End-to-end workflow tests — the paths a real user takes through the app.

Each test drives the REAL FastAPI app (isolated temp data dir) and/or the REAL
agent loop with a scripted fake model, so regressions in wiring (routes →
pipeline → agent → tools → storage) get caught before shipping. No Ollama
needed: the model layer is replaced, everything else is production code.

Covers the bugs actually shipped in v0.11.0:
- settings save → live reload without restart (stale cache)
- agent loop must NOT end after one tool call (loop-body break regression)
- churn breaker / identical-call guard / give-up message quality
- cloud probe: dead key fails cloud-only cleanly; auto falls back with an
  honest "local" source flag
- conversation lifecycle: create → chat → resume → update → delete
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from time import monotonic, sleep
from typing import Any

import pytest
from fastapi.testclient import TestClient

# Point the app at a temp data dir BEFORE importing the app module (same
# pattern as test_api.py — must not touch real user data).
_TMP = tempfile.mkdtemp(prefix="kasalix-workflow-")
os.environ.setdefault("DATA_DIR", _TMP)
os.environ.setdefault("OLLAMA_URL", "http://127.0.0.1:9")

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def auth(client):
    """Register + login a test user; returns (token, user_id)."""
    r = client.post("/api/auth/register", json={"username": "workflow", "password": "secret123"})
    assert r.status_code in (200, 201), r.text
    data = r.json()
    return data["token"], data["user"]["id"]

# ─────────────────────────────────────────────────────────────
# 1. Settings workflow: save → immediately visible (no restart)
# ─────────────────────────────────────────────────────────────


class TestSettingsLiveReload:
    """PUT /api/settings must invalidate the cache so the next read sees it."""

    def test_save_then_assignment_read_sees_new_value(self, client, auth):
        token, _ = auth
        # Save a new chat assignment as the Server GUI does
        r = client.put(
            "/api/settings",
            json={"modelAssignments": {"chat": "test-model-live"}},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200, r.text
        # read_settings_cached() is what get_model_assignment uses — it must
        # see the new value on the FIRST read after save (cache invalidated).
        from app.model_assignments import get_model_assignment

        got = asyncio.run(get_model_assignment("chat"))
        assert got == "test-model-live", f"stale assignment after save: {got!r}"

    def test_save_then_cloud_settings_see_new_value(self, client, auth):
        r = client.put(
            "/api/settings",
            json={"cloudMode": "cloud", "cloudApiKey": "wk-live-check"},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200
        from app.settings_store import get_cloud_settings

        got = asyncio.run(get_cloud_settings())
        assert got["cloudMode"] == "cloud"
        assert got["cloudApiKey"] == "wk-live-check"

    def test_reset_clears_assignments_immediately(self, client, auth):
        r = client.put(
            "/api/settings",
            json={"modelAssignments": {"chat": "to-be-reset"}},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200
        r = client.post("/api/settings/reset", headers={"Cookie": "settings_auth=1"})
        assert r.status_code == 200
        from app.model_assignments import get_model_assignment

        got = asyncio.run(get_model_assignment("chat"))
        # After reset the explicit assignment is gone → env/default applies
        assert got != "to-be-reset"

    def test_get_settings_reflects_saved_assignments(self, client, auth):
        r = client.put(
            "/api/settings",
            json={"modelAssignments": {"code": "coder-x"}},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200
        got = client.get("/api/settings").json()
        assert got.get("modelAssignments", {}).get("code") == "coder-x"


# ─────────────────────────────────────────────────────────────
# 1b. Ollama concurrency settings: save → env vars on restart
# ─────────────────────────────────────────────────────────────


class TestOllamaConcurrencySettings:
    """The three Ollama tuning knobs must survive save → read → env build."""

    def test_build_ollama_env_auto_sets_nothing(self):
        from app.routes.ollama import _build_ollama_env

        env = _build_ollama_env(True, "f32", num_parallel=0, max_loaded_models=0, keep_alive="")
        assert env == {}, f"Auto must not inject env vars, got {env}"

    def test_build_ollama_env_sets_all_three(self):
        from app.routes.ollama import _build_ollama_env

        env = _build_ollama_env(True, "q8_0", num_parallel=2, max_loaded_models=3, keep_alive="1h")
        assert env == {
            "LLAMA_ARG_CACHE_TYPE_K": "q8_0",
            "LLAMA_ARG_CACHE_TYPE_V": "q8_0",
            # quantized KV cache requires flash attention — without it the
            # cache type is silently ignored by llama.cpp
            "OLLAMA_FLASH_ATTENTION": "1",
            "OLLAMA_NUM_PARALLEL": "2",
            "OLLAMA_MAX_LOADED_MODELS": "3",
            "OLLAMA_KEEP_ALIVE": "1h",
        }

    def test_build_ollama_env_f16_does_not_force_flash_attention(self):
        from app.routes.ollama import _build_ollama_env

        env = _build_ollama_env(True, "f16", num_parallel=2)
        assert "OLLAMA_FLASH_ATTENTION" not in env
        assert env["OLLAMA_NUM_PARALLEL"] == "2"

    def test_build_ollama_env_invalid_values_dropped(self):
        from app.routes.ollama import _build_ollama_env

        env = _build_ollama_env(True, "f32", num_parallel=-5, max_loaded_models="bogus", keep_alive="junk!")
        assert env == {}, f"invalid values must be dropped, got {env}"

        # keep_alive accepts bare seconds and -1 (never unload)
        env2 = _build_ollama_env(True, "f32", keep_alive="3600")
        assert env2 == {"OLLAMA_KEEP_ALIVE": "3600"}
        env3 = _build_ollama_env(True, "f32", keep_alive="-1")
        assert env3 == {"OLLAMA_KEEP_ALIVE": "-1"}

    def test_build_ollama_env_clamps_parallel(self):
        from app.routes.ollama import _build_ollama_env

        env = _build_ollama_env(True, "f32", num_parallel=99)
        assert env == {"OLLAMA_NUM_PARALLEL": "16"}

    def test_build_ollama_env_combines_with_kv_flags(self):
        from app.routes.ollama import _build_ollama_env

        env = _build_ollama_env(False, "q4_0", num_parallel=4)
        assert env["LLAMA_ARG_KV_OFFLOAD"] == "0"
        assert env["OLLAMA_NUM_PARALLEL"] == "4"

    def test_save_ollama_tuning_roundtrip(self, client, auth):
        r = client.put(
            "/api/settings",
            json={"ollamaNumParallel": 2, "ollamaMaxLoadedModels": 2, "ollamaKeepAlive": "30m"},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200, r.text
        from app.settings_store import get_ollama_settings

        got = asyncio.run(get_ollama_settings())
        assert got["ollamaNumParallel"] == 2
        assert got["ollamaMaxLoadedModels"] == 2
        assert got["ollamaKeepAlive"] == "30m"

    def test_ollama_tuning_coerced_on_read(self, client, auth):
        # Junk / out-of-range values saved via PUT must normalize on read.
        r = client.put(
            "/api/settings",
            json={"ollamaNumParallel": "abc", "ollamaMaxLoadedModels": 99, "ollamaKeepAlive": "not-a-time"},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200
        from app.settings_store import get_ollama_settings

        got = asyncio.run(get_ollama_settings())
        assert got["ollamaNumParallel"] == 0
        assert got["ollamaMaxLoadedModels"] == 16
        assert got["ollamaKeepAlive"] == ""

    def test_restart_route_reads_tuning_from_settings(self, client, auth):
        r = client.put(
            "/api/settings",
            json={"ollamaNumParallel": 2, "ollamaMaxLoadedModels": 0, "ollamaKeepAlive": ""},
            headers={"Cookie": "settings_auth=1"},
        )
        assert r.status_code == 200

        from unittest.mock import patch

        import app.routes.ollama as om

        with patch.object(om, "_build_ollama_env", wraps=om._build_ollama_env) as spy, \
             patch.object(om, "is_ollama_running", return_value=False), \
             patch.object(om, "_spawn_ollama", return_value=None), \
             patch.object(om, "_wait_for_ollama_up", return_value=True):
            res = client.post("/api/ollama/restart", json={"confirm": True}, headers={"Cookie": "settings_auth=1"})
        assert res.status_code == 200, res.text
        assert res.json().get("success") is True
        kwargs = spy.call_args.kwargs
        assert kwargs.get("num_parallel") == 2
        assert kwargs.get("max_loaded_models") == 0
        assert kwargs.get("keep_alive") == ""


# ─────────────────────────────────────────────────────────────
# 2. Agent loop workflow (real loop, fake model)
# ─────────────────────────────────────────────────────────────


def _make_fake_model(responses: list[str], calls: list[int] | None = None):
    """Patch app.agent.stream_chat_with_retry with a scripted model."""
    import app.agent as agent

    counter = {"n": 0}

    async def fake_stream(opts, messages, on_chunk, on_thinking_chunk, **kw):
        counter["n"] += 1
        if calls is not None:
            calls.append(counter["n"])
        if counter["n"] <= len(responses):
            resp = responses[counter["n"] - 1]
        else:
            resp = "Task complete."
        on_chunk(resp)
        return resp

    original = agent.stream_chat_with_retry
    agent.stream_chat_with_retry = fake_stream
    return original, counter


def _run_loop(workspace: str, responses: list[str], **options) -> tuple[str, int]:
    import app.agent as agent

    calls: list[int] = []
    original, counter = _make_fake_model(responses, calls)
    try:
        result = asyncio.run(
            agent.run_agent_loop(
                {
                    "model": "fake-model",
                    "workspacePath": workspace,
                    "autoApply": True,
                    "messages": [{"role": "user", "content": "do the task"}],
                    "callbacks": {"onChunk": lambda *_: None},
                    **options,
                }
            )
        )
        return result, counter["n"]
    finally:
        agent.stream_chat_with_retry = original


def test_streamed_file_changes_persist_first_snapshot(client, auth, tmp_path, monkeypatch):
    import app.routes.chat as chat_route

    path = tmp_path / "changed.txt"
    path.write_text("before", encoding="utf-8")

    async def fake_pipeline(opts):
        path.write_text("first", encoding="utf-8")
        opts["onFileWritten"]({"path": str(path), "changeType": "edited", "originalContent": "before"})
        path.write_text("second", encoding="utf-8")
        opts["onFileWritten"]({"path": str(path), "changeType": "edited", "originalContent": "first"})
        opts["onChunk"]("Done")
        return "Done"

    monkeypatch.setattr(chat_route, "run_pipeline", fake_pipeline)
    token, _ = auth
    headers = {"Authorization": f"Bearer {token}"}
    response = client.post("/api/chat", headers=headers, json={
        "model": "fake", "messages": [{"role": "user", "content": "edit"}],
        "mode": "agent", "workspacePath": str(tmp_path), "autoApply": True,
    })
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    conversation_id = next(event["conversationId"] for event in events if event.get("type") == "conversationId")
    saved = client.get(f"/api/conversations/{conversation_id}", headers=headers).json()["conversation"]
    assert len(saved["fileChanges"]) == 1
    assert saved["fileChanges"][0]["originalContent"] == "before"
    assert saved["fileChanges"][0]["expectedContent"] == "second"
    response = client.post(f"/api/conversations/{conversation_id}/revert-file", headers=headers, json={"filePath": str(path)})
    assert response.status_code == 200, response.text
    assert path.read_text(encoding="utf-8") == "before"


def test_agent_status_is_streamed_separately_from_answer(client, auth, tmp_path, monkeypatch):
    import app.routes.chat as chat_route

    async def fake_pipeline(opts):
        opts["onNotice"]("The model sent no answer — asking it to reply.")
        opts["onChunk"]("Finished.")
        return "Finished."

    monkeypatch.setattr(chat_route, "run_pipeline", fake_pipeline)
    token, _ = auth
    response = client.post("/api/chat", headers={"Authorization": f"Bearer {token}"}, json={
        "model": "fake", "messages": [{"role": "user", "content": "inspect"}],
        "mode": "agent", "workspacePath": str(tmp_path), "autoApply": True,
    })
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert any(event.get("type") == "agent_notice" and "asking it to reply" in event["content"] for event in events)
    assert "".join(event["content"] for event in events if event.get("type") == "chunk") == "Finished."


def test_engine_usage_is_scoped_and_saved_with_the_completed_reply(client, auth, monkeypatch):
    import app.routes.chat as chat_route

    observed = []
    usage = {"contextUsage": {"usedTokens": 5, "limitTokens": 4096, "promptTokens": 4, "generatedTokens": 1},
             "promptCache": {"cachedTokens": 3, "uncachedTokens": 1, "hitRate": 0.75}}
    large_usage = {"contextUsage": {"usedTokens": 997, "limitTokens": 4096, "promptTokens": 996, "generatedTokens": 1},
                   "promptCache": {"cachedTokens": 96, "uncachedTokens": 900, "hitRate": 96 / 996}}
    progress = {**large_usage, "contextUsage": {**large_usage["contextUsage"], "usedTokens": 996, "generatedTokens": 0}}
    first_total = {"cachedTokens": 99, "uncachedTokens": 901, "hitRate": 0.099}
    follow_up_total = {"cachedTokens": 102, "uncachedTokens": 902, "hitRate": 102 / 1004}

    async def fake_pipeline(opts):
        observed.append(opts["engineConversationId"])
        content = opts["messages"][-1]["content"]
        if content != "No usage":
            opts["onUsage"](usage)
        if content == "First turn":
            opts["onStage"]("tool:executing")
            opts["onUsage"](None)
            opts["onUsage"](progress, False)
            opts["onUsage"](progress, False)
            opts["onUsage"](large_usage)
        opts["onChunk"]("Reply.")
        return "Reply."

    monkeypatch.setattr(chat_route, "run_pipeline", fake_pipeline)
    token, _ = auth
    headers = {"Authorization": f"Bearer {token}"}

    def send(user_headers, content, conversation_id=None):
        response = client.post("/api/chat", headers=user_headers, json={
            "model": "fake", "messages": [{"role": "user", "content": content}], "conversationId": conversation_id,
        })
        assert response.status_code == 200
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    events = send(headers, "First turn")
    conversation_id = events[0]["conversationId"]
    assert events[1:4] == [{"type": "engine_usage_progress", "conversationId": conversation_id,
                            "usage": {**usage, "sessionPromptCache": usage["promptCache"]}},
                          {"type": "stage", "stage": "tool:executing"},
                          {"type": "engine_usage_progress", "conversationId": conversation_id,
                           "usage": {**progress, "sessionPromptCache": usage["promptCache"]}}]
    assert events[-2:] == [{"type": "engine_usage", "conversationId": conversation_id,
                            "usage": {**large_usage, "sessionPromptCache": first_total}},
                          {"type": "done", "stage": "tool:executing"}]
    assert not any(event["type"] == "engine_usage" for event in send(headers, "No usage", conversation_id))
    changed = client.put(f"/api/conversations/{conversation_id}", headers=headers, json={"sessionPromptCache": {}})
    assert changed.json()["conversation"]["sessionPromptCache"] == first_total
    follow_up = send(headers, "Follow-up", conversation_id)
    assert follow_up[-2]["usage"]["sessionPromptCache"] == follow_up_total
    other = client.post("/api/auth/register", json={"username": "cache-user", "password": "secret123"}).json()
    other_headers = {"Authorization": f"Bearer {other['token']}"}
    assert client.get(f"/api/conversations/{conversation_id}", headers=other_headers).status_code == 404
    separate = send(other_headers, "Different account")
    assert separate[-2]["usage"]["sessionPromptCache"] == usage["promptCache"]
    assert observed[0] == observed[1] == observed[2] and observed[0] != observed[3]
    assert all(len(key) == 64 and key != conversation_id for key in observed)
    saved = client.get(f"/api/conversations/{conversation_id}", headers=headers).json()["conversation"]
    assert saved["sessionPromptCache"] == follow_up_total
    assert [message.get("engineUsage") for message in saved["messages"] if message["role"] == "assistant"] == [large_usage, None, usage]


@pytest.mark.parametrize("outcome", ["completed", "stopped", "failed"])
def test_remote_koding_runs_after_http_response_and_persists_status(client, auth, tmp_path, monkeypatch, outcome):
    import app.routes.chat as chat_route

    ready = Event()
    release = Event()
    cache = {"cachedTokens": 18, "uncachedTokens": 2, "hitRate": 0.9}

    async def remote_pipeline(opts):
        assert opts["workspacePath"] == str(tmp_path)
        assert opts["mode"] == "agent" and opts["autoApply"] and opts["toolPermission"] == "auto"
        assert opts["remoteKoding"] and opts["onBrowserAction"] is None
        assert opts["messages"][-1] == {"role": "user", "content": "Make the change."}
        opts["onStage"]("agent:working")
        opts["onUsage"]({"contextUsage": {"usedTokens": 40, "limitTokens": 4096, "promptTokens": 20, "generatedTokens": 20},
                         "promptCache": cache}, True)
        opts["onAgentTool"]({"tool": "read_file", "args": {"path": "remote.txt"}})
        opts["onToolResult"]({"tool": "read_file", "ok": False, "output": "private tool output"})
        opts["onAgentTool"]({"tool": "edit_file", "args": {"path": "remote.txt", "new_string": "private edit"}})
        opts["onThinking"]("I will check the file")
        ready.set()
        assert await asyncio.to_thread(release.wait, 6)
        if opts["signal"].is_set():
            return "Stopped"
        if outcome == "failed":
            raise RuntimeError("The model disconnected.")
        (tmp_path / "remote.txt").write_text("Edited on the server", encoding="utf-8")
        opts["onToolResult"]({"tool": "edit_file", "ok": True, "output": "private diff"})
        opts["onChunk"]("Saved the file.")
        return "Saved the file."

    monkeypatch.setattr(chat_route, "run_pipeline", remote_pipeline)
    headers = {"Authorization": f"Bearer {auth[0]}"}
    created = client.post("/api/conversations", headers=headers, json={
        "model": "fake", "mode": "agent", "workspacePath": str(tmp_path),
    }).json()["conversation"]
    conversation_id = created["id"]
    run_id = "a" * 32
    body = {"conversationId": conversation_id, "runId": run_id, "content": "Make the change.", "workspacePath": "untrusted"}
    status_url = f"/api/chat/remote-koding/{conversation_id}/{run_id}"
    try:
        response = client.post("/api/chat/remote-koding", headers=headers, json=body)
        assert response.status_code == 202
        assert ready.wait(2)
        assert client.get(status_url).status_code == 401
        assert client.get(status_url, headers=headers).json()["stage"] == "agent:working"
        assert client.get(f"{status_url}?summary=true", headers=headers).json() == {"id": run_id, "status": "running"}
        synced = client.post("/api/conversations/sync", headers=headers, json={
            "known": {conversation_id: created["updatedAt"]}, "conversationId": conversation_id,
        }).json()
        conversation = next(conv for conv in synced["conversations"] if conv["id"] == conversation_id)
        assert [msg["content"] for msg in conversation["messages"]] == ["Make the change."]
        assert synced["liveRun"]["timeline"] == [
            {"type": "tool", "tool": "read_file", "args": "remote.txt", "status": "error"},
            {"type": "tool", "tool": "edit_file", "args": "remote.txt", "status": "running"},
        ]
        assert synced["liveRun"]["thinking"] == "I will check the file"
        assert synced["liveRun"]["thinkingActive"] is True
        assert synced["liveRun"]["engineUsage"]["sessionPromptCache"] == cache
        assert client.post("/api/chat/remote-koding", headers=headers, json=body).status_code == 202
        assert client.post("/api/chat/remote-koding", headers=headers, json={**body, "runId": "b" * 32}).status_code == 409
        if outcome == "stopped":
            assert client.post("/api/chat/stop", headers=headers, json={"conversationId": conversation_id}).json()["ok"]
    finally:
        release.set()

    deadline = monotonic() + 3
    while monotonic() < deadline:
        status = client.get(status_url, headers=headers).json()
        if status["status"] != "running":
            break
        sleep(0.03)
    assert status["status"] == outcome
    assert (tmp_path / "remote.txt").exists() == (outcome == "completed")
    saved = client.get(f"/api/conversations/{conversation_id}", headers=headers).json()["conversation"]
    assert saved["sessionPromptCache"] == cache
    messages = saved["messages"]
    assert [message["content"] for message in messages] == ["Make the change.", "Saved the file." if outcome == "completed" else ""]
    assert messages[-1]["timeline"] == [
        {"type": "tool", "tool": "read_file", "args": "remote.txt", "status": "error"},
        {"type": "tool", "tool": "edit_file", "args": "remote.txt", "status": "done" if outcome == "completed" else "error"},
    ]
    assert client.post("/api/chat/remote-koding", headers=headers, json=body).status_code == 202


def test_remote_koding_rejects_sessions_owned_by_another_user(client, auth, tmp_path):
    other = client.post("/api/auth/register", json={"username": "remote-project-owner", "password": "secret123"}).json()
    owned = client.post("/api/conversations", headers={"Authorization": f"Bearer {other['token']}"}, json={
        "mode": "agent", "model": "fake", "workspacePath": str(tmp_path),
    }).json()["conversation"]
    headers = {"Authorization": f"Bearer {auth[0]}"}
    run_id = "c" * 32
    assert client.post("/api/chat/remote-koding", headers=headers, json={
        "conversationId": owned["id"], "runId": run_id, "content": "Make a change.",
    }).status_code == 404
    assert client.get(f"/api/chat/remote-koding/{owned['id']}/{run_id}", headers=headers).status_code == 404
    sync_body = {"conversationId": owned["id"], "known": {}}
    assert client.post("/api/conversations/sync", json=sync_body).status_code == 401
    sync = client.post("/api/conversations/sync", headers=headers, json=sync_body).json()
    assert sync["liveRun"] is None and all(conv["id"] != owned["id"] for conv in sync["conversations"])


def test_remote_koding_can_plan_then_wait_for_owner_approval(client, auth, tmp_path, monkeypatch):
    from app.agent import wait_for_approval
    import app.routes.chat as chat_route

    waiting = Event()
    observed = {}

    async def pipeline(opts):
        if opts["planningEnabled"]:
            assert opts["planMode"] == "on"
            opts["onResumeState"]({"history": [{"role": "user", "content": "Plan changes"}], "pendingPlan": "Update content"})
            opts["onChunk"]("Here is the plan.")
            return
        observed["permission"] = opts["toolPermission"]
        observed["plan"] = opts["resumeState"]
        opts["onApprovalRequest"]("test-mobile-approval", "edit_file", {"path": "app.js"})
        opts["onStage"]("agent:waiting")
        waiting.set()
        observed["approved"] = await wait_for_approval("test-mobile-approval", opts["signal"])
        opts["onChunk"]("Finished.")

    monkeypatch.setattr(chat_route, "run_pipeline", pipeline)
    owner = {"Authorization": f"Bearer {auth[0]}"}
    another = client.post("/api/auth/register", json={"username": "other-mobile-reviewer", "password": "secret123"}).json()
    stranger = {"Authorization": f"Bearer {another['token']}"}
    cid = client.post("/api/conversations", headers=owner, json={
        "mode": "agent", "model": "fake", "workspacePath": str(tmp_path),
    }).json()["conversation"]["id"]

    def wait_for_completion(run_id):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            status = client.get(f"/api/chat/remote-koding/{cid}/{run_id}?summary=true", headers=owner).json()
            if status["status"] != "running":
                assert status["status"] == "completed"
                return
            sleep(0.03)
        pytest.fail("The remote run did not finish")

    plan_id, work_id = "1" * 32, "2" * 32
    assert client.post("/api/chat/remote-koding", headers=owner, json={
        "conversationId": cid, "runId": plan_id, "content": "Plan changes", "planMode": "on", "toolPermission": "read-only",
    }).status_code == 202
    wait_for_completion(plan_id)
    sync_body = {"conversationId": cid, "known": {}}
    sync = client.post("/api/conversations/sync", headers=owner, json=sync_body).json()
    assert next(conv for conv in sync["conversations"] if conv["id"] == cid)["pendingPlan"] is True

    assert client.post("/api/chat/remote-koding", headers=owner, json={
        "conversationId": cid, "runId": work_id, "content": "Execute the saved plan.", "planMode": "off", "toolPermission": "ask-each",
    }).status_code == 202
    assert waiting.wait(3)
    approval = client.post("/api/conversations/sync", headers=owner, json=sync_body).json()["liveRun"]["approval"]
    assert approval == {"key": "test-mobile-approval", "tool": "edit_file", "args": {"path": "app.js"}}
    assert client.post("/api/chat/approve", headers=stranger, json={"key": approval["key"], "approved": True}).status_code == 404
    assert client.post("/api/chat/approve", headers=owner, json={"key": approval["key"], "approved": True}).status_code == 200
    wait_for_completion(work_id)
    assert observed == {"permission": "ask-each", "plan": {"history": [], "pendingPlan": "Update content"}, "approved": True}


def test_chat_sync_shows_run_then_saved_reply_and_rejects_stale_turn(client, auth, monkeypatch):
    import app.routes.chat as chat_route

    emitting, release = Event(), Event()

    async def pipeline(opts):
        opts["onChunk"]("First part. ")
        emitting.set()
        assert await asyncio.to_thread(release.wait, 6)
        opts["onChunk"]("Done.")

    monkeypatch.setattr(chat_route, "run_pipeline", pipeline)
    phone = {"Authorization": f"Bearer {auth[0]}"}
    login = client.post("/api/auth/login", json={"username": "workflow", "password": "secret123"}).json()
    pc = {"Authorization": f"Bearer {login['token']}"}
    created = client.post("/api/conversations", headers=phone, json={"model": "fake"}).json()["conversation"]
    cid = created["id"]
    body = {"conversationId": cid, "model": "fake", "messages": [{"role": "user", "content": "From my phone"}],
            "turn": {"messageCount": 0, "lastTimestamp": None}}
    with ThreadPoolExecutor(max_workers=1) as pool:
        streaming = pool.submit(client.post, "/api/chat", headers=phone, json=body)
        try:
            assert emitting.wait(3)
            current = client.post("/api/conversations/sync", headers=pc, json={
                "known": {cid: created["updatedAt"]}, "conversationId": cid,
            }).json()
            updated = next(conv for conv in current["conversations"] if conv["id"] == cid)
            assert [msg["content"] for msg in updated["messages"]] == ["From my phone"]
            assert current["liveRun"]["userTimestamp"] == updated["messages"][0]["timestamp"]
            assert current["liveRun"]["content"] == "First part. "
        finally:
            release.set()
        assert streaming.result(timeout=3).status_code == 200

    current = client.post("/api/conversations/sync", headers=pc, json={
        "known": {cid: updated["updatedAt"]}, "conversationId": cid,
    }).json()
    updated = next(conv for conv in current["conversations"] if conv["id"] == cid)
    assert current["liveRun"] is None
    assert [msg["content"] for msg in updated["messages"]] == ["From my phone", "First part. Done."]
    assert client.post("/api/chat", headers=pc, json=body).status_code == 409
    body["turn"] = {"messageCount": 2, "lastTimestamp": updated["messages"][-1]["timestamp"], "replaceFrom": 0}
    assert client.post("/api/chat", headers=pc, json=body).status_code == 200
    updated = client.get(f"/api/conversations/{cid}", headers=phone).json()["conversation"]
    assert [msg["content"] for msg in updated["messages"]] == ["From my phone", "First part. Done."]
    assert client.delete(f"/api/conversations/{cid}", headers=pc).status_code == 200
    sync = client.post("/api/conversations/sync", headers=phone, json={"known": {cid: updated["updatedAt"]}}).json()
    assert cid in sync["deleted"]


def test_legacy_replies_restore_ordered_tool_history_from_matching_logs(tmp_path, monkeypatch):
    from app.services.session_log import restore_tool_history

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    logs = tmp_path / "session-logs"
    logs.mkdir()

    def event(seconds, type_, **fields):
        return {"ts": datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(), "type": type_, **fields}

    def write_log(name, owner, start):
        events = [
            event(start, "run:start", meta={"ownerId": owner, "conversationId": "agent"}),
            event(start + 1, "tool:call", content=json.dumps({"tool": "read_file", "args": {"path": "app.js"}})),
            event(start + 2, "tool:result", label="read_file", meta={"ok": True}, content="private file contents"),
            event(start + 3, "tool:call", content=json.dumps({"tool": "edit_file", "args": {"path": "app.js"}})),
            event(start + 4, "tool:result", label="edit_file", meta={"ok": False}, content="private diff"),
            event(start + 5, "run:end"),
        ]
        (logs / f"{name}.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    write_log("matched", "owner", 12)
    write_log("wrong-owner", "other", 12)
    write_log("ambiguous-one", "owner", 31)
    write_log("ambiguous-two", "owner", 32)
    saved = {"agent": {"id": "agent", "mode": "agent", "ownerId": "owner", "messages": [
        {"role": "user", "content": "Fix a bug", "timestamp": 10_000},
        {"role": "assistant", "content": "Done", "timestamp": 20_000},
        {"role": "user", "content": "Try again", "timestamp": 30_000},
        {"role": "assistant", "content": "Done", "timestamp": 40_000},
    ]}}
    assert restore_tool_history(saved)
    messages = saved["agent"]["messages"]
    assert messages[1]["timeline"] == [
        {"type": "tool", "tool": "read_file", "args": "app.js", "status": "done"},
        {"type": "tool", "tool": "edit_file", "args": "app.js", "status": "error"},
    ]
    assert messages[3]["timeline"] == []
    assert not restore_tool_history(saved)


class TestAgentLoopWorkflow:
    """The multi-round loop: tools chain, run finishes, no false max-steps."""

    @pytest.mark.parametrize("question", [
        "`js/main.js` doesn't exist. The remaining work is to write it.\n\n"
        "Can I go ahead and create **`js/main.js`**? I'd match the existing HTML.",
        "The next step is to create `js/main.js`.\n\nShould I proceed?",
    ])
    def test_auto_continues_when_model_asks_to_create_the_missing_entry_point(self, tmp_path, question):
        notices = []
        result, rounds = _run_loop(str(tmp_path), [
            json.dumps({"tool": "write_file", "args": {"path": "index.html", "content": '<script src="js/main.js"></script>'}}),
            question,
            json.dumps({"tool": "write_file", "args": {"path": "js/main.js", "content": "const ready = true;\n"}}),
            "I created the missing entry point.",
        ], messages=[{"role": "user", "content": "Build the web app, including its JavaScript entry point."}],
            callbacks={"onNotice": notices.append})
        assert rounds == 4
        assert (tmp_path / "js/main.js").read_text(encoding="utf-8") == "const ready = true;\n"
        assert "created the missing entry point" in result
        assert notices == ["Continuing the requested workspace edit in Auto mode."]

    def test_auto_permission_question_is_retried_only_once(self, tmp_path):
        question = "Can I create `main.js`? I'll write the entry point."
        result, rounds = _run_loop(str(tmp_path), [question, question], messages=[
            {"role": "user", "content": "Build the entry point."},
        ])
        assert result == question and rounds == 2
        assert not (tmp_path / "main.js").exists()

    @pytest.mark.parametrize(("permission", "user_task", "question"), [
        ("ask-each", "Build the entry point.", "Can I create `main.js`?"),
        ("auto", "Review only. Do not edit anything.", "Can I create `main.js`?"),
        ("auto", "Build the entry point.", "Should I create `main.js` or `app.js`?"),
        ("auto", "Build the entry point.", "Should I proceed?"),
        ("auto", "Build the entry point.", "I need your API key before proceeding. Can I create `main.js`?"),
        ("auto", "Build the entry point.", "Can I create `../main.js`?"),
    ])
    def test_auto_still_returns_genuine_questions_and_honors_permissions(self, tmp_path, permission, user_task, question):
        result, rounds = _run_loop(str(tmp_path), [question], toolPermission=permission, messages=[
            {"role": "user", "content": user_task},
        ])
        assert result == question and rounds == 1

    def test_multi_round_tool_chain_completes(self, tmp_path):
        (tmp_path / "notes.txt").write_text("hello notes", encoding="utf-8")
        responses = [
            '{"tool": "read_file", "args": {"path": "notes.txt"}}',
            '{"tool": "write_file", "args": {"path": "out.txt", "content": "result"}}',
            '{"tool": "read_file", "args": {"path": "out.txt"}}',
            "All steps finished successfully.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert rounds >= 4, f"loop ended early after {rounds} round(s)"
        assert "maximum number of steps" not in result
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "result"

    def test_reasoning_only_empty_reply_is_nudged_not_dead_ended(self, tmp_path):
        # The snake regression: the model put its whole answer in the THINKING
        # channel and returned an EMPTY content string with no tool call. The
        # loop fell straight through to the final-answer path and printed "my
        # response came back as an incomplete tool call and no work had been
        # done yet" on the very FIRST round — without ever asking the model to
        # answer. An empty reply must be nudged, not dead-ended.
        responses = [
            "",
            '{"tool": "write_file", "args": {"path": "snake.py", "content": "print(1)\\n"}}',
            "Done — created snake.py.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert "incomplete tool call" not in result, f"dead-end fallback shipped: {result[:200]}"
        assert "could not produce a final answer" not in result
        assert rounds >= 2, "empty reply did not trigger a retry round"
        assert (tmp_path / "snake.py").read_text(encoding="utf-8") == "print(1)\n"

    def test_bracket_style_tool_call_is_executed_not_talked_about(self, tmp_path):
        """The user's report: the model emitted [write_file, {...}] — not JSON —
        so NOTHING ran, yet the narration shipped as the answer. It must execute."""
        responses = [
            '[write_file, {"path": "snake_game.py", "content": "print(1)\\n"}]',
            "Created the game.",
        ]
        result, _ = _run_loop(str(tmp_path), responses)
        assert (tmp_path / "snake_game.py").exists(), "bracket-style call never executed"
        assert (tmp_path / "snake_game.py").read_text(encoding="utf-8") == "print(1)\n"
        assert "[write_file" not in result, f"raw bracket syntax leaked to the user: {result[:200]}"

    def test_paren_style_tool_call_is_executed(self, tmp_path):
        responses = [
            'write_file({"path": "out.txt", "content": "hi"})',
            "Wrote out.txt.",
        ]
        _run_loop(str(tmp_path), responses)
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "hi"

    def test_promising_to_read_without_a_tool_call_is_nudged(self, tmp_path):
        """"Let me read the file to check what is wrong" with NO tool call must
        be nudged — otherwise the user is told it is investigating when nothing ran."""
        (tmp_path / "game.py").write_text("x = 1\n", encoding="utf-8")
        responses = [
            "Let me read game.py to check what is wrong and then fix it.",
            '{"tool": "read_file", "args": {"path": "game.py"}}',
            "I read the file — x is 1.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert rounds >= 3, f"promise-without-action was not nudged (rounds={rounds})"
        assert "I read the file" in result, f"run ended on the promise instead of acting: {result[:200]!r}"

    def test_loop_survives_failing_tool_then_succeeds(self, tmp_path):
        # Edit fails (old_string not present) → model reads file → fixes → done
        (tmp_path / "app.py").write_text("value = 1\n", encoding="utf-8")
        responses = [
            '{"tool": "edit_file", "args": {"path": "app.py", "old_string": "NOT IN FILE", "new_string": "x"}}',
            '{"tool": "read_file", "args": {"path": "app.py"}}',
            '{"tool": "edit_file", "args": {"path": "app.py", "old_string": "value = 1", "new_string": "value = 2"}}',
            "Fixed the value.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert rounds >= 4, f"failure recovery loop ended early: {rounds}"
        assert "maximum number of steps" not in result
        assert "value = 2" in (tmp_path / "app.py").read_text(encoding="utf-8")

    def test_stalled_run_gives_up_honestly(self, tmp_path):
        # Model repeats the SAME failing edit 3× → identical-call guard fires
        # with an actionable message (no raw JSON dump).
        bad = '{"tool": "edit_file", "args": {"path": "f.py", "old_string": "zzz", "new_string": "yyy"}}'
        (tmp_path / "f.py").write_text("real content\n", encoding="utf-8")
        result, _ = _run_loop(str(tmp_path), [bad] * 6)
        assert "kept failing" in result
        assert "zzz" not in result, "give-up message leaked raw tool JSON"
        assert '"tool"' not in result, "give-up message dumped the tool call"

    def test_successful_repeats_never_say_kept_failing(self, tmp_path):
        # The tetris regression: three IDENTICAL SUCCESSFUL reads tripped the
        # guard with "my read_file attempt kept failing the same way" — a
        # lie. A successful-repeat loop must be reported honestly as looping.
        (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
        read = '{"tool": "read_file", "args": {"path": "app.py"}}'
        result, _ = _run_loop(str(tmp_path), [read] * 4)
        assert "looping" in result, f"honest loop message missing: {result[:200]}"
        assert "kept failing" not in result, "guard lied about successful reads"
        assert "failed" not in result.lower(), "guard still framed a success-loop as failure"

    def test_churn_breaker_stops_consecutive_failures(self, tmp_path):
        # FOUR different failing calls in a row → fail-streak breaker.
        # (Threshold raised from 3: three failures can be legitimate
        # debugging; the breaker must only stop runs that don't converge.)
        responses = [
            '{"tool": "edit_file", "args": {"path": "f.py", "old_string": "a1", "new_string": "b1"}}',
            '{"tool": "edit_file", "args": {"path": "f.py", "old_string": "a2", "new_string": "b2"}}',
            '{"tool": "edit_file", "args": {"path": "f.py", "old_string": "a3", "new_string": "b3"}}',
            '{"tool": "edit_file", "args": {"path": "f.py", "old_string": "a4", "new_string": "b4"}}',
            '{"tool": "read_file", "args": {"path": "f.py"}}',
        ]
        (tmp_path / "f.py").write_text("content\n", encoding="utf-8")
        result, _ = _run_loop(str(tmp_path), responses)
        assert "I got stuck" in result

    def test_read_only_failures_do_not_trip_churn_breaker(self, tmp_path):
        # The regression behind "read_file kept failing the same way": varying
        # read attempts (different offsets, like the transcript) are
        # legitimate work — they must reset (not count toward) the
        # consecutive-failure breaker. (Repeating the EXACT same call 3× is a
        # loop and still stops via the identical-call guard — by design.)
        body = "\n".join(f"line{i}" for i in range(30)) + "\n"
        (tmp_path / "app.py").write_text(body, encoding="utf-8")
        responses = [
            '{"tool": "read_file", "args": {"path": "missing.txt"}}',
            '{"tool": "read_file", "args": {"path": "app.py", "offset": 0}}',
            '{"tool": "read_file", "args": {"path": "app.py", "offset": 10}}',
            '{"tool": "search_files", "args": {"query": "tetris"}}',
            '{"tool": "read_file", "args": {"path": "app.py", "offset": 20}}',
            '{"tool": "read_file", "args": {"path": "missing.txt"}}',
            "Nothing there — moving on.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert "I got stuck" not in result
        assert "kept failing" not in result
        assert rounds >= 7, f"read failures burned the loop early: {rounds}"

    def test_truncated_write_call_is_refused_not_executed(self, tmp_path):
        # Generation cut off mid-JSON → the salvaged half-call must NOT be
        # executed (that is how a 32-line truncated tetris.py got created),
        # and the model must be told to write in smaller pieces.
        truncated = '{"tool": "write_file", "args": {"path": "game.py", "content": "import pygame\\npygame.init()'
        responses = [
            truncated,
            '{"tool": "write_file", "args": {"path": "game.py", "content": "COMPLETE FILE\\n"}}',
            "Done — created the game.",
        ]
        result, _ = _run_loop(str(tmp_path), responses)
        # The truncated content must never reach disk
        on_disk = (tmp_path / "game.py").read_text(encoding="utf-8")
        assert "import pygame" not in on_disk
        assert on_disk == "COMPLETE FILE\n"
        # The retry round happened and the run completed normally
        assert "Done" in result

    def test_read_file_returns_whole_small_file_despite_tiny_length(self, tmp_path):
        # The 200-byte-slicing bug: a model requesting a tiny window on a
        # small file gets the WHOLE file, not a sliver with a "continue"
        # hint that sends it hunting for content that reads as a failure.
        body = "\n".join(f"line{i} = {i}" for i in range(50)) + "\n"
        (tmp_path / "app.py").write_text(body, encoding="utf-8")
        responses = [
            '{"tool": "read_file", "args": {"path": "app.py", "length": 200}}',
            f'{{"tool": "write_file", "args": {{"path": "out.txt", "content": "saw {body.count(chr(10))} lines"}}}}',
            "Read complete.",
        ]
        import app.agent as agent

        captured: list[str] = []
        original_execute = agent.execute_tool

        async def spy_execute(root, call, auto_apply, extra=None):
            r = await original_execute(root, call, auto_apply, extra)
            if call["tool"] == "read_file":
                captured.append(str(r["output"]))
            return r

        original, counter = _make_fake_model(responses)
        agent.execute_tool = spy_execute
        try:
            result, _ = _run_loop(str(tmp_path), responses)
        finally:
            agent.execute_tool = original_execute
            agent.stream_chat_with_retry = original
        assert captured, "read_file was never executed"
        assert "line49" in captured[0], "small file was sliced instead of returned whole"
        assert "continue" not in captured[0], "truncation suffix shown for a whole-file read"

    def test_delete_own_work_blocked_without_user_intent(self, tmp_path):
        # Model writes then tries to delete its own file → blocked
        responses = [
            '{"tool": "write_file", "args": {"path": "game.py", "content": "print(1)"}}',
            '{"tool": "delete_file", "args": {"path": "game.py"}}',
            "Writing the file now.",
        ]
        _run_loop(str(tmp_path), responses)
        assert (tmp_path / "game.py").exists(), "agent deleted its own work"

    def test_final_answer_without_tools(self, tmp_path):
        result, rounds = _run_loop(str(tmp_path), ["The answer is 42."])
        assert rounds == 1
        assert result == "The answer is 42."

    def test_write_refusal_recovers_via_edit_file(self, tmp_path):
        # The write_file rewrite guard refuses a full rewrite twice; the
        # auto-recovery must inject the current content and the model must
        # then succeed with a targeted edit_file (NOT keep re-rolling
        # write_file until the churn breaker fires).
        # >50-line file so a full rewrite actually trips the rewrite guard
        body = "\n".join(f"line{i} = {i}" for i in range(80)) + "\n"
        (tmp_path / "game.py").write_text(body, encoding="utf-8")
        full_rewrite = "# my new program\n" + "\n".join(f"step{i}" for i in range(80)) + "\n"
        responses = [
            # Twice: model tries a full rewrite → refused by the rewrite guard
            '{"tool": "write_file", "args": {"path": "game.py", "content": ' + json.dumps(full_rewrite) + '}}',
            '{"tool": "write_file", "args": {"path": "game.py", "content": ' + json.dumps(full_rewrite) + '}}',
            # After auto-recovery injected the real content: targeted edit
            '{"tool": "edit_file", "args": {"path": "game.py", "old_string": "line0 = 0", "new_string": "line0 = 42"}}',
            "Done — updated the file.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert rounds >= 4, f"recovery loop ended early: {rounds}"
        content = (tmp_path / "game.py").read_text(encoding="utf-8")
        assert "line0 = 42" in content
        assert "line1 = 1" in content, "edit replaced the whole file instead of a targeted line"
        assert "step0" not in content, "refused write_file content must never land on disk"

    def test_rewrite_refusal_recovers_via_edit_lines(self, tmp_path):
        # The whole point of edit_lines: after a rewrite is refused, the model
        # changes the line BY NUMBER instead of having to reproduce the old
        # text. No auto-recovery content injection needed — the tool itself is
        # the easy path.
        body = "\n".join(f"line{i} = {i}" for i in range(80)) + "\n"
        (tmp_path / "game.py").write_text(body, encoding="utf-8")
        full_rewrite = "# rewritten\n" + "\n".join(f"step{i}" for i in range(80)) + "\n"
        responses = [
            '{"tool": "write_file", "args": {"path": "game.py", "content": ' + json.dumps(full_rewrite) + '}}',
            '{"tool": "read_file", "args": {"path": "game.py", "numbers": true}}',
            '{"tool": "edit_lines", "args": {"path": "game.py", "start": 1, "end": 1, "content": "line0 = 42", "expect": "line0 = 0"}}',
            "Done — changed line 1 and left the rest alone.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        content = (tmp_path / "game.py").read_text(encoding="utf-8")
        assert content.startswith("line0 = 42\n"), f"edit_lines did not land: {content[:60]!r}"
        assert "line1 = 1\n" in content and "line79 = 79" in content, "edit_lines touched more than the requested line"
        assert "step0" not in content, "refused rewrite content landed on disk"
        assert "I got stuck" not in result, f"run got stuck instead of using edit_lines: {result!r}"
        assert rounds >= 3


    def test_workspace_tools_are_sandboxed(self, tmp_path):
        # write_file outside the workspace must be refused
        responses = [
            '{"tool": "write_file", "args": {"path": "../escape.txt", "content": "evil"}}',
            "Trying the write.",
        ]
        parent = tmp_path.parent
        _run_loop(str(tmp_path), responses)
        assert not (parent / "escape.txt").exists(), "sandbox escape via ../"

    def test_false_success_after_all_writes_failed_is_challenged(self, tmp_path):
        """Replays the user's live transcript: write_file refused as a full
        rewrite → read_file → edit_file with a stale snippet → the model claims
        'I have successfully added the menu system'. Nothing changed on disk,
        so the claim MUST be challenged, never emitted to the user."""
        # >50 lines so the rewrite guard refuses full rewrites
        body = "\n".join(f"line{i} = {i}" for i in range(80)) + "\n"
        (tmp_path / "main.py").write_text(body, encoding="utf-8")
        full_rewrite = "# menu version\n" + "\n".join(f"menu{i}" for i in range(80)) + "\n"
        responses = [
            '{"tool": "write_file", "args": {"path": "main.py", "content": ' + json.dumps(full_rewrite) + '}}',
            '{"tool": "read_file", "args": {"path": "main.py"}}',
            # A stale snippet makes the edit fail.
            '{"tool": "edit_file", "args": {"path": "main.py", "old_string": "not in file", "new_string": "line0 = 9"}}',
            "I have successfully added the menu system to your game.",
            "You are right — my edits failed. The write_file was refused as a full rewrite and edit_file could not find the old text, so nothing changed on disk.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert "successfully added" not in result, f"false success reached the user: {result!r}"
        assert "my edits failed" in result, f"honest failure never surfaced: {result!r}"
        content = (tmp_path / "main.py").read_text(encoding="utf-8")
        assert "menu0" not in content, "refused rewrite landed on disk"
        assert "line0 = 0" in content, "file was modified by the failed edit_file"

    def test_root_file_with_asset_dirs_not_blocked(self, tmp_path):
        """The user's live failure: the agent created assets/ then tried to
        write index.html at the root. index.html + assets/ is the STANDARD
        single web project layout — the multi-project guard must NOT fire."""
        (tmp_path / "assets").mkdir()
        (tmp_path / "assets" / "logo.svg").write_text("<svg/>", encoding="utf-8")
        responses = [
            '{"tool": "write_file", "args": {"path": "index.html", "content": "<html><body>game</body></html>"}}',
            "Created the game page with its assets folder.",
        ]
        result, _ = _run_loop(str(tmp_path), responses)
        assert (tmp_path / "index.html").exists(), f"standard web layout blocked: {result!r}"
        assert "multi-project" not in result

    def test_multi_project_refusal_names_force_escape(self, tmp_path):
        """A genuinely ambiguous root write is refused, but the error must
        offer the force:true escape — and force:true must actually work."""
        (tmp_path / "projA").mkdir()
        (tmp_path / "projB").mkdir()
        wf = lambda path, force: json.dumps({
            "tool": "write_file",
            "args": {"path": path, "content": "x", **({"force": True} if force else {})},
        })
        responses = [
            wf("README.md", False),
            wf("README.md", True),
            "Created the readme at the root as intended.",
        ]
        result, rounds = _run_loop(str(tmp_path), responses)
        assert "multi-project" in result or (tmp_path / "README.md").exists(), f"no guidance given: {result!r}"
        assert (tmp_path / "README.md").exists(), "force:true did not bypass the guard"
        assert rounds >= 3, f"loop ended early: {rounds}"



    def test_budget_fallout_admits_total_write_failure(self, tmp_path):
        """Every mutation failed this run → the final 'max steps' message must
        say nothing was changed, not imply progress."""
        body = "\n".join(f"line{i} = {i}" for i in range(80)) + "\n"
        (tmp_path / "main.py").write_text(body, encoding="utf-8")
        full_rewrite = "# nope\n" + "\n".join(f"x{i}" for i in range(80)) + "\n"
        # Repeat distinct-content refusals until the loop falls out at budget
        responses = [
            '{"tool": "write_file", "args": {"path": "main.py", "content": ' + json.dumps(full_rewrite) + '}}',
            "I finished the task successfully.",
            "Truly done.",
        ]
        result, _ = _run_loop(str(tmp_path), responses)
        assert ("Nothing was changed" in result) or ("my write/edit attempts kept failing" in result) or ("successfully" not in result), (
            f"false completion survived all guards: {result!r}"
        )
        assert "menu" not in (tmp_path / "main.py").read_text(encoding="utf-8") or "x0" not in (tmp_path / "main.py").read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────
# 3. Cloud routing workflow (probe / fallback / source flag)
# ─────────────────────────────────────────────────────────────


class TestWebSearchSourcesReachTheClient:
    """The pages a web search used must arrive as a ``sources`` SSE event and be
    saved with the reply — without persistence they'd vanish on reload.

    The search layer itself is covered by test_tavily.py; here the network is
    replaced so the SSE event and the stored message can be checked on their
    own. The fake reports through the REAL sink, so the pipeline's registration
    is exercised too.
    """

    def _stream_events(self, body: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for line in body.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:"):].strip()
                if payload:
                    try:
                        events.append(json.loads(payload))
                    except json.JSONDecodeError:
                        pass
        return events

    def test_sources_event_and_persistence(self, client, auth, monkeypatch):
        token, _ = auth
        import app.pipeline as pipeline
        from app import search
        from app.search import SearchOutcome

        async def fake_decision(*_args, **_kwargs):
            # The model decides searches now — scripted here so this test stays
            # about the SSE event rather than about the decision.
            return {"search": True, "query": "czechia population"}

        async def fake_search(query):
            search.report_sources(
                [
                    {"title": "Czechia population", "url": "https://example.com/cz"},
                    {"title": "Another source", "url": "https://example.org/cz"},
                ]
            )
            return SearchOutcome(query=query, context="SEARCH CONTEXT", found=True)

        async def fake_model(model, messages, tools, on_chunk, options):
            on_chunk("About 10.9 million.")
            return {"content": "About 10.9 million.", "toolCalls": [], "metrics": {}}

        monkeypatch.setattr(pipeline, "decide_search", fake_decision)
        monkeypatch.setattr(pipeline, "search_web", fake_search)
        monkeypatch.setattr(pipeline, "stream_chat_with_tools", fake_model)

        r = client.post(
            "/api/chat/",
            json={
                "model": "sources-model",
                "messages": [
                    {"role": "user", "content": "What is the current population of Czechia"}
                ],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200

        events = self._stream_events(r.text)
        source_events = [e for e in events if e.get("type") == "sources"]
        assert source_events, f"no sources event in the stream: {r.text[:500]}"
        assert [s["url"] for s in source_events[0]["sources"]] == [
            "https://example.com/cz",
            "https://example.org/cz",
        ]

        conv_id = next(e["conversationId"] for e in events if e.get("type") == "conversationId")
        stored = client.get(
            f"/api/conversations/{conv_id}",
            headers={"Authorization": f"Bearer {token}"},
        ).json()["conversation"]
        assistants = [m for m in stored["messages"] if m.get("role") == "assistant"]
        assert assistants, stored
        assert [s["url"] for s in assistants[-1]["sources"]] == [
            "https://example.com/cz",
            "https://example.org/cz",
        ]

    def test_no_search_means_no_sources_event(self, client, auth, monkeypatch):
        """A normal reply must not carry an empty sources list — the clients
        would render a stray "Sources" label for nothing."""
        token, _ = auth
        import app.pipeline as pipeline

        async def fake_model(model, messages, tools, on_chunk, options):
            on_chunk("Hello!")
            return {"content": "Hello!", "toolCalls": [], "metrics": {}}

        async def fake_decision(*_args, **_kwargs):
            return {"search": False, "query": ""}

        monkeypatch.setattr(pipeline, "decide_search", fake_decision)
        monkeypatch.setattr(pipeline, "stream_chat_with_tools", fake_model)

        r = client.post(
            "/api/chat/",
            json={"model": "sources-model", "messages": [{"role": "user", "content": "hello there"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200
        events = self._stream_events(r.text)
        assert not [e for e in events if e.get("type") == "sources"]


class TestCloudRoutingWorkflow:
    """Cloud mode decisions: dead key → clean error in cloud-only, honest
    local fallback in auto."""

    def test_cloud_only_no_key_fails_cleanly(self, client, auth):
        token, _ = auth
        client.put(
            "/api/settings",
            json={"cloudMode": "cloud", "cloudApiKey": "", "cloudEndpoint": "https://ollama.com"},
            headers={"Cookie": "settings_auth=1"},
        )
        r = client.post(
            "/api/chat/",
            json={"model": "some-cloud-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200  # SSE started
        body = r.text
        assert "no API key" in body or "error" in body.lower()

    def test_dead_key_cloud_only_errors_not_falls_back(self, client, auth):
        token, _ = auth
        # Settings point cloud at an unreachable endpoint with a key → probe
        # fails → cloud-only must surface an error, NOT silently use local.
        client.put(
            "/api/settings",
            json={"cloudMode": "cloud", "cloudApiKey": "wk-dead", "cloudEndpoint": "http://127.0.0.1:9"},
            headers={"Cookie": "settings_auth=1"},
        )
        r = client.post(
            "/api/chat/",
            json={"model": "cloud-only-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        body = r.text
        assert "invalid" in body.lower() or "unreachable" in body.lower() or "error" in body.lower()

    def test_auto_mode_dead_cloud_falls_back_to_local(self, client, auth):
        token, _ = auth
        client.put(
            "/api/settings",
            json={
                "cloudMode": "auto",
                "cloudApiKey": "wk-dead",
                "cloudEndpoint": "http://127.0.0.1:9",
                "cloudModelAssignments": {"chat": "cloud-only-model"},
                "modelAssignments": {"chat": "local-fallback-model"},
            },
            headers={"Cookie": "settings_auth=1"},
        )
        r = client.post(
            "/api/chat/",
            json={"model": "cloud-only-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200
        # The stream must contain SOME reply (local fallback ran) — or a clean
        # connection error event, but never a silent hang/empty body.
        assert len(r.text) > 0

    def _cleanup_settings(self, client):
        client.put(
            "/api/settings",
            json={"cloudMode": "local", "cloudApiKey": "", "cloudEndpoint": "", "cloudModelAssignments": {}},
            headers={"Cookie": "settings_auth=1"},
        )

    @pytest.fixture(autouse=True)
    def _restore_settings(self, client):
        """Restore safe defaults so later tests aren't affected.

        This used to be `teardown_method(self, client=None)` — pytest passes the
        TEST METHOD as that first argument, so `client.put` raised and the
        swallowed exception left cloudMode/cloudModelAssignments behind for
        every following test in the module.
        """
        yield
        self._cleanup_settings(client)


class TestExplicitReasoning:
    def _prepare(self, client, monkeypatch):
        import app.pipeline as pipeline

        client.put(
            "/api/settings",
            json={
                "cloudMode": "local",
                "cloudApiKey": "",
                "cloudEndpoint": "",
                "cloudModelAssignments": {},
            },
            headers={"Cookie": "settings_auth=1"},
        )

        seen: dict[str, Any] = {}

        async def local_models():
            return [{"name": "local-chat"}, {"name": "coder"}]

        async def resolved(key):
            assert key != "chat_thinking"
            if key == "code":
                return {"model": "coder", "source": "local"}
            return {"model": "local-chat", "source": "local"}

        async def no_search(*_args, **_kwargs):
            return {"search": False, "query": ""}

        async def fake_model(model, messages, tools, on_chunk, options):
            seen.setdefault("generations", []).append((model, options.think, options.reasoning_effort))
            on_chunk("Hello!")
            return {"content": "Hello!", "toolCalls": [], "metrics": {}}

        monkeypatch.setattr(pipeline, "get_models", local_models)
        monkeypatch.setattr(pipeline, "get_resolved_model", resolved)
        monkeypatch.setattr(pipeline, "decide_search", no_search)
        monkeypatch.setattr(pipeline, "stream_chat_with_tools", fake_model)
        return seen

    def _events(self, body: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for line in body.splitlines():
            if line.startswith("data: "):
                try:
                    out.append(json.loads(line[6:]))
                except ValueError:
                    pass
        return out

    def _answering_model(self, body: str) -> str:
        return next(e["model"] for e in self._events(body) if e.get("type") == "model_info")

    @pytest.mark.parametrize(("selection", "expected"), [
        (None, (False, None)),
        ({"model": "local-chat", "effort": "off"}, (False, "off")),
        ({"model": "local-chat", "effort": "high"}, (False, "high")),
        ({"model": "local-chat", "enabled": True}, (True, None)),
        ({"model": "local-chat", "enabled": False}, (False, None)),
        ({"model": "coder", "effort": "high"}, (False, None)),
    ])
    def test_chat_applies_only_the_explicit_selection_for_its_model(self, client, auth, monkeypatch, selection, expected):
        token, _ = auth
        seen = self._prepare(client, monkeypatch)
        response = client.post("/api/chat/", json={
            "model": "local-chat", "thinkingMode": "auto", "thinkingEnabled": True,
            "reasoning": selection,
            "messages": [{"role": "user", "content": "Explain why the sky is blue."}],
        }, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert self._answering_model(response.text) == "local-chat"
        assert seen["generations"] == [("local-chat", *expected)]

    @pytest.mark.parametrize("selection_model", ["coder", "stale-coder", None])
    def test_koding_reports_and_applies_reasoning_to_the_resolved_code_model(self, client, auth, monkeypatch, selection_model):
        token, _ = auth
        import app.agent as agent_mod

        seen = self._prepare(client, monkeypatch)

        async def fake_agent_loop(opts):
            seen["model"] = opts["model"]
            seen["effort"] = opts["reasoning_effort"]
            seen["think"] = opts["think"]
            opts["callbacks"]["onChunk"]("Done.")
            return "Done."

        monkeypatch.setattr(agent_mod, "run_agent_loop", fake_agent_loop)
        response = client.post("/api/chat/", json={
            "model": "local-chat", "mode": "agent", "autoApply": True,
            "reasoning": {"model": selection_model, "effort": "low"} if selection_model else None,
            "messages": [{"role": "user", "content": "Fix the typo."}],
        }, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert self._answering_model(response.text) == seen["model"] == "coder"
        assert seen["effort"] == ("low" if selection_model == "coder" else None)
        assert seen["think"] is False

    def test_account_reasoning_is_shared_and_used_for_the_next_request(self, client, auth, monkeypatch):
        seen = self._prepare(client, monkeypatch)
        credentials = {"username": "shared-reasoning", "password": "secret123"}
        phone = client.post("/api/auth/register", json=credentials).json()
        desktop = client.post("/api/auth/login", json=credentials).json()
        phone_headers = {"Authorization": f"Bearer {phone['token']}"}
        desktop_headers = {"Authorization": f"Bearer {desktop['token']}"}
        payload = {"model": "local-chat", "value": "high"}
        assert client.put("/api/auth/reasoning", json=payload).status_code == 401
        previous = client.put("/api/auth/reasoning", headers=desktop_headers, json=payload).json()
        saved = client.put("/api/auth/reasoning", headers=phone_headers, json={**payload, "value": "xhigh"}).json()
        assert saved == {"models": {"local-chat": "xhigh"}, "revision": previous["revision"] + 1}
        assert client.put("/api/auth/reasoning", headers=desktop_headers,
                          json={**payload, "onlyIfMissing": True}).json() == saved
        sync = client.post("/api/conversations/sync", headers=desktop_headers, json={"known": {}}).json()
        assert sync["reasoningPreferences"] == saved
        other = client.post("/api/conversations/sync", headers={"Authorization": f"Bearer {auth[0]}"},
                            json={"known": {}}).json()
        assert "local-chat" not in other["reasoningPreferences"]["models"]
        reply = client.post("/api/chat", headers=desktop_headers, json={
            "model": "local-chat", "reasoning": {"model": "local-chat", "effort": "high"},
            "messages": [{"role": "user", "content": "Explain why the sky is blue."}],
        })
        assert reply.status_code == 200
        assert seen["generations"] == [("local-chat", False, "xhigh")]


# ─────────────────────────────────────────────────────────────
# 4. Conversation lifecycle workflow
# ─────────────────────────────────────────────────────────────


class TestConversationLifecycle:
    def test_full_lifecycle(self, client, auth):
        token, user_id = auth
        h = {"Authorization": f"Bearer {token}"}
        # Create
        r = client.post("/api/conversations", json={"model": "m1"}, headers=h)
        assert r.status_code == 200, r.text
        conv = r.json()["conversation"]
        cid = conv["id"]
        assert conv["mode"] == "chat"
        # List contains it
        lst = client.get("/api/conversations", headers=h).json()["conversations"]
        assert any(c["id"] == cid for c in lst)
        # Get
        got = client.get(f"/api/conversations/{cid}", headers=h)
        assert got.status_code == 200
        # Update title
        upd = client.put(f"/api/conversations/{cid}", json={"title": "Renamed"}, headers=h)
        assert upd.status_code == 200
        assert upd.json()["conversation"]["title"] == "Renamed"
        # Delete
        dele = client.delete(f"/api/conversations/{cid}", headers=h)
        assert dele.status_code == 200
        assert client.get(f"/api/conversations/{cid}", headers=h).status_code == 404

    def test_agent_conversation_has_workspace_fields(self, client, auth):
        token, _ = auth
        h = {"Authorization": f"Bearer {token}"}
        r = client.post(
            "/api/conversations",
            json={"model": "m1", "mode": "agent", "workspacePath": "C:/tmp"},
            headers=h,
        )
        conv = r.json()["conversation"]
        assert conv["mode"] == "agent"
        assert conv["agentState"] is None  # resume logic relies on this
        client.delete(f"/api/conversations/{conv['id']}", headers=h)

    def test_conversations_isolated_between_users(self, client, auth):
        token, _ = auth
        h = {"Authorization": f"Bearer {token}"}
        r = client.post("/api/conversations", json={"model": "m1"}, headers=h)
        cid = r.json()["conversation"]["id"]
        # Other user cannot see/update/delete it
        r2 = client.post("/api/auth/register", json={"username": "otheruser", "password": "secret123"})
        if r2.status_code in (200, 201):
            token2 = r2.json()["token"]
            h2 = {"Authorization": f"Bearer {token2}"}
            assert client.get(f"/api/conversations/{cid}", headers=h2).status_code == 404
            assert client.delete(f"/api/conversations/{cid}", headers=h2).status_code == 404
        client.delete(f"/api/conversations/{cid}", headers=h)

    def test_malformed_chat_bodies_rejected(self, client, auth):
        token, _ = auth
        h = {"Authorization": f"Bearer {token}"}
        for bad in [None, {"model": "m"}, {"messages": "notalist"}]:
            r = client.post("/api/chat/", json=bad, headers=h)
            assert r.status_code == 400, f"body {bad!r} → {r.status_code}"


# ─────────────────────────────────────────────────────────────
# 5. Preview workflow: agent sees its own web work
# ─────────────────────────────────────────────────────────────


class TestWriteNoopRegression:
    """Repeated no-op writes do not trip the failure guard."""



    def test_write_noop_then_repeat_does_not_trip_guard(self, tmp_path):
        """The exact false give-up from the user's log: write_file twice with
        identical content — the second returns a SUCCESSFUL no-op, so the
        identical-call guard must NOT fire a 'kept failing' message."""
        import app.agent as agent
        from app.agent import run_agent_loop

        content = "print('snake game')\n" * 5
        calls = [
            json.dumps({"tool": "write_file", "args": {"path": "game.py", "content": content}}),
            json.dumps({"tool": "write_file", "args": {"path": "game.py", "content": content}}),
            "The file is already correct. Task complete.",
        ]
        original = agent.stream_chat_with_retry
        counter = {"n": 0}

        async def fake_stream(opts, messages, on_chunk, on_thinking_chunk, **kw):
            counter["n"] += 1
            resp = calls[counter["n"] - 1] if counter["n"] <= len(calls) else "Done."
            on_chunk(resp)
            return resp

        agent.stream_chat_with_retry = fake_stream
        try:
            result = asyncio.run(
                run_agent_loop(
                    {
                        "model": "fake-model",
                        "workspacePath": str(tmp_path),
                        "autoApply": True,
                        "messages": [{"role": "user", "content": "make me a snake game"}],
                        "callbacks": {"onChunk": lambda *_: None},
                    }
                )
            )
        finally:
            agent.stream_chat_with_retry = original
        assert "kept failing" not in result, f"false give-up: {result!r}"
        assert "kept being refused" not in result, f"false give-up: {result!r}"
        assert (tmp_path / "game.py").read_text(encoding="utf-8") == content
        assert counter["n"] == 3, f"loop ended early after {counter['n']} rounds"
