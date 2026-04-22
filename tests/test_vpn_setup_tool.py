import json
import asyncio
from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_vpn_setup_registered():
    from agent.tools import get_registry

    names = {t["name"] for t in get_registry().list_available()}
    assert "vpn_setup" in names


@pytest.mark.asyncio
async def test_vpn_setup_diagnose(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call("vpn_setup", {"action": "diagnose", "provider": "warp"})
    assert res["ok"] is True
    payload = json.loads(res["output"])
    assert payload.get("provider") == "warp"
    assert "sudo_non_interactive" in payload
    assert "commands" in payload


@pytest.mark.asyncio
async def test_vpn_setup_install_requires_confirm(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call("vpn_setup", {"action": "install", "provider": "openvpn"})
    assert res["ok"] is True
    assert res["output"].startswith("ASK: confirmation requise")


@pytest.mark.asyncio
async def test_vpn_setup_connect_warp_absent_returns_ask(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    monkeypatch.setattr(tmod.shutil, "which", lambda _cmd: None)
    reg = get_registry()
    res = await reg.call("vpn_setup", {"action": "connect", "provider": "warp"})
    assert res["ok"] is True
    assert res["output"].startswith("ASK: warp-cli absent")


@pytest.mark.asyncio
async def test_loop_run_shell_allows_safe_and_chain(tmp_path):
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_gen,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    out = await loop._run_shell("echo alpha && echo beta")
    assert "$ echo alpha" in out
    assert "$ echo beta" in out
    assert "rc=0" in out


@pytest.mark.asyncio
async def test_loop_run_shell_allows_brave_command(tmp_path, monkeypatch):
    import agent.loop as lmod
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    called = {}

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def _fake_exec(*argv, **kwargs):
        called["argv"] = argv
        called["kwargs"] = kwargs
        return _FakeProc()

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    monkeypatch.setattr(lmod.asyncio, "create_subprocess_exec", _fake_exec)

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_gen,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    out = await loop._run_shell("brave https://www.google.com")
    assert out.startswith("rc=0")
    assert called["argv"][0] in {"brave", "brave-browser"}


@pytest.mark.asyncio
async def test_loop_run_shell_brave_sandbox_fallback_no_sandbox(tmp_path, monkeypatch):
    import agent.loop as lmod
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    calls = []

    class _ProcFatal:
        returncode = 0

        async def communicate(self):
            return b"", b"FATAL: sandbox/linux/suid/client/setuid_sandbox_host.cc:166"

    class _ProcOk:
        returncode = 0

        async def communicate(self):
            return b"Opening in existing browser session.", b""

    async def _fake_exec(*argv, **kwargs):
        _ = kwargs
        calls.append(list(argv))
        if len(calls) == 1:
            return _ProcFatal()
        return _ProcOk()

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    monkeypatch.setattr(lmod.asyncio, "create_subprocess_exec", _fake_exec)

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_gen,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    out = await loop._run_shell("brave https://www.google.com")
    assert "fallback brave mode compat utilisé" in out
    assert any("--no-sandbox" in c for c in calls)


@pytest.mark.asyncio
async def test_verify_done_criteria_rejects_abandon_only(tmp_path):
    from agent.loop import AgentLoop
    from agent.task import AgentTask, TaskStore

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_gen,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    task = AgentTask(goal="ouvrir brave")
    task.steps = ["RUN: brave https://www.google.com"]
    task.current_step = 1
    task.results = ["[STEP 1 ABANDON] max retries atteint"]
    ok, evidence = await loop._verify_done_criteria(task)
    assert ok is False
    assert "Aucune étape réussie" in evidence


@pytest.mark.asyncio
async def test_verify_run_fails_on_fatal_stderr(tmp_path):
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_gen,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    ok = await loop._verify(
        "RUN: brave https://www.google.com",
        "rc=0\nSTDERR: FATAL: sandbox misconfigured",
    )
    assert ok is False


def test_heuristic_plan_vpn():
    from agent.loop import _heuristic_plan

    plan = _heuristic_plan("installe un vpn gratuit sur ubuntu")
    assert plan
    assert plan[0].startswith("TOOL: vpn_setup")


def test_heuristic_plan_browser_brave_google():
    from agent.loop import _heuristic_plan

    plan = _heuristic_plan("daccord ouvre google sur brave")
    assert plan
    assert plan[0].startswith("RUN: brave https://www.google.com")


def test_heuristic_plan_browser_google_query():
    from agent.loop import _heuristic_plan

    plan = _heuristic_plan("recherche chat mignon sur google sur brave")
    assert plan
    assert plan[0].startswith("RUN: brave https://www.google.com/search?q=")


def test_browser_launch_failed_detects_fatal_in_stdout():
    from agent.loop import _browser_launch_failed

    assert _browser_launch_failed(0, "", "FATAL: sandbox misconfigured") is True


@pytest.mark.asyncio
async def test_plan_fallback_when_model_unavailable(tmp_path):
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    async def _fail(*_args, **_kwargs):
        raise RuntimeError("model down")

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_fail,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    steps = await loop._plan("installer vpn warp")
    assert steps
    assert steps[0].startswith("TOOL: vpn_setup")


@pytest.mark.asyncio
async def test_verify_run_fails_on_fatal_in_stdout(tmp_path):
    from agent.loop import AgentLoop
    from agent.task import TaskStore

    async def _gen(_model, _prompt, timeout=0):
        _ = timeout
        return "OUI"

    loop = AgentLoop(
        store=TaskStore(tmp_path / "tasks"),
        generate_fn=_gen,
        planner_model="p",
        executor_model="e",
        reviewer_model="r",
        workdir=Path("/tmp"),
    )
    ok = await loop._verify(
        "RUN: brave https://www.google.com",
        "rc=0\nFATAL: sandbox misconfigured\nINFO: fallback navigateur utilisé (xdg-open https://www.google.com)",
    )
    assert ok is False
