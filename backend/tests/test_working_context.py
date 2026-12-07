import pytest

from app import agent, capabilities
from app.agent import build_working_summary, prune_to_budget


def test_summary_retains_goal_progress_and_failure_evidence():
    history = [{"role": "user", "content": "[TOOL RESULT — run_command]\nFAILED: 2 tests failed"}]
    summary = build_working_summary(history, [{"role": "user", "content": "Fix login without changing the API"}], ["edit_file: login.py"], "Inspect login\nRun tests")
    assert "Fix login without changing the API" in summary
    assert "edit_file: login.py" in summary
    assert "FAILED: 2 tests failed" in summary
    assert "Inspect login" in summary


def test_pruned_tool_result_retains_failure_at_end():
    messages = [{"role": "system", "content": "system"}]
    messages += [{"role": "user", "content": "[TOOL RESULT — run_command]\n" + "x" * 12000 + "\nFAILED exit code 7"} for _ in range(8)]
    result = prune_to_budget(messages, 16_000)
    assert result["didCompact"]
    assert any("FAILED exit code 7" in m["content"] for m in result["messages"])
    assert all("Output received and processed" not in m["content"] for m in result["messages"])


@pytest.mark.parametrize(("percent", "used", "compacted"), [
    (80, 22_000, False),
    (80, 135_000, False),
    (50, 135_000, True),
    (100, 210_000, True),
])
@pytest.mark.asyncio
async def test_koding_compacts_based_on_measured_usage_and_threshold(tmp_path, monkeypatch, percent, used, compacted):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.txt").write_text("example", encoding="utf-8")
    (workspace / "other.txt").write_text("more example", encoding="utf-8")
    rounds = []
    chunks = []

    async def capacity(*_):
        return 262_144

    async def model_capabilities(_model):
        return {"vision": False, "tools": False}

    async def action(opts, messages, on_chunk, _on_thinking, _timeout):
        rounds.append(messages)
        if len(rounds) <= 2:
            opts["on_usage"]({"contextUsage": {"usedTokens": used, "limitTokens": 262_144,
                                               "promptTokens": 21_000, "generatedTokens": used - 21_000}}, True)
            path = "app.txt" if len(rounds) == 1 else "other.txt"
            on_chunk('{"tool":"read_file","args":{"path":"' + path + '"}}')
        else:
            opts["roundMeta"]["structuredFinal"] = True
            on_chunk("The example file is readable.")

    monkeypatch.setattr(agent, "coding_context_window", capacity)
    monkeypatch.setattr(capabilities, "get_model_capabilities", model_capabilities)
    monkeypatch.setattr(agent, "stream_agent_action", action)
    messages = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Earlier entry {i} " + "x" * 1300}
                for i in range(60)]
    messages.append({"role": "user", "content": "Read app.txt."})
    await agent.run_agent_loop({
        "model": "qwen.gguf", "workspacePath": str(workspace), "messages": messages, "autoApply": True,
        "toolPermission": "read-only", "kodingActionSettings": {"contextCompactionPercent": percent},
        "callbacks": {"onChunk": chunks.append},
    })
    assert len(rounds) == 3
    assert any(msg["content"].startswith("Earlier entry 0 ") for msg in rounds[0])
    assert any(msg["content"].startswith("Earlier entry 0 ") for msg in rounds[1]) is not compacted
    assert any(msg["content"].startswith(agent.WORKING_SUMMARY_HEADER) for msg in rounds[1]) is compacted
    assert sum("Context compacted" in chunk for chunk in chunks) == int(compacted)
    assert "Read app.txt." in "\n".join(msg["content"] for msg in rounds[1])


def test_context_threshold_is_bounded_and_grows_with_context():
    assert agent.compaction_percent(None) == 80
    assert agent.compaction_percent({"contextCompactionPercent": 100}) == 80
    assert agent.compaction_percent({"contextCompactionPercent": 43}) == 40
    assert agent.compaction_budget(22_000, 262_144, 80) is None
    assert agent.compaction_budget(22_000, 24_000, 80) == 17_280
