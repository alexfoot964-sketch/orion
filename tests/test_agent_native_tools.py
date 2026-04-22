import asyncio
from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_tool_registry_to_ollama_tools_shape():
    from agent.tools import get_registry

    reg = get_registry()
    tools = reg.to_ollama_tools()
    assert isinstance(tools, list)
    assert tools
    first = tools[0]
    assert first.get("type") == "function"
    fn = first.get("function", {})
    assert "name" in fn
    assert "parameters" in fn


@pytest.mark.asyncio
async def test_agent_loop_native_tool_calling_flow(monkeypatch, tmp_path):
    from agent.loop import AgentLoop
    from agent.task import AgentTask, TaskStore
    import agent.tools as tools_mod

    class _FakeRegistry:
        def to_ollama_tools(self):
            return [
                {
                    "type": "function",
                    "function": {
                        "name": "ping_tool",
                        "description": "tool fake",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ]

        async def call(self, name, params):
            if name != "ping_tool":
                return {"ok": False, "output": "", "error": "unknown"}
            return {"ok": True, "output": f"pong:{params.get('value', '')}", "error": ""}

    calls = {"n": 0}

    async def _chat_fn(model, messages, tools, timeout=60):
        _ = (model, messages, tools, timeout)
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "ping_tool",
                            "arguments": {"value": "ok"},
                        }
                    }
                ],
            }
        return {"content": "Mission terminée", "tool_calls": []}

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    monkeypatch.setattr("agent.loop.ORION_AGENT_NATIVE_TOOL_CALLING", True)
    monkeypatch.setattr(tools_mod, "get_registry", lambda: _FakeRegistry())

    store = TaskStore(tmp_path / "tasks")
    loop = AgentLoop(
        store=store,
        generate_fn=_gen,
        chat_fn=_chat_fn,
        planner_model="planner",
        executor_model="executor",
        reviewer_model="reviewer",
        workdir=Path("/tmp"),
    )

    task = AgentTask(goal="test native mode")
    store.save(task)
    await loop.start(task)

    for _ in range(40):
        if not loop.is_running(task.id):
            break
        await asyncio.sleep(0.05)

    saved = store.load(task.id)
    assert saved is not None
    assert saved.status == "done"
    assert any("[TOOL ping_tool]" in r for r in saved.results)
    assert saved.done_evidence.startswith("Mission terminée")


@pytest.mark.asyncio
async def test_agent_loop_native_fallback_to_legacy_on_chat_404(monkeypatch, tmp_path):
    from agent.loop import AgentLoop
    from agent.task import AgentTask, TaskStore

    async def _chat_fn(*_args, **_kwargs):
        raise RuntimeError("native chat error: HTTPStatusError 404 /api/chat")

    async def _gen(_model, prompt, timeout=0):
        _ = timeout
        # Planner: one deterministic step
        if "Réponds UNIQUEMENT avec les étapes numérotées" in prompt:
            return "1. CHAT: test fallback"
        # Reviewer
        return "OUI"

    monkeypatch.setattr("agent.loop.ORION_AGENT_NATIVE_TOOL_CALLING", True)

    store = TaskStore(tmp_path / "tasks")
    loop = AgentLoop(
        store=store,
        generate_fn=_gen,
        chat_fn=_chat_fn,
        planner_model="planner",
        executor_model="executor",
        reviewer_model="reviewer",
        workdir=Path("/tmp"),
    )

    task = AgentTask(goal="fallback 404")
    store.save(task)
    await loop.start(task)

    for _ in range(40):
        if not loop.is_running(task.id):
            break
        await asyncio.sleep(0.05)

    saved = store.load(task.id)
    assert saved is not None
    assert saved.status == "done"
    assert any("fallback" in r.lower() for r in saved.results) or saved.current_step >= 1
