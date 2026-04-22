import json
import time
from pathlib import Path

import pytest


def test_registry_contains_meta_tools():
    from agent.tools import get_registry

    names = {t["name"] for t in get_registry().list_available()}
    assert "list_tools" in names
    assert "create_tool" in names
    assert "modify_self" in names


@pytest.mark.asyncio
async def test_create_tool_registers_and_executes(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()

    tool_name = f"tmp_echo_{int(time.time() * 1000)}"
    code = (
        "async def handler(params):\n"
        "    value = str(params.get('value', ''))\n"
        "    return f'ECHO:{value}'\n"
    )

    created = await reg.call(
        "create_tool",
        {
            "name": tool_name,
            "description": "Echo de test",
            "code": code,
            "safe": True,
            "test_params": {"value": "ok"},
        },
    )
    assert created["ok"] is True
    payload = json.loads(created["output"])
    assert payload["ok"] is True
    assert payload["name"] == tool_name
    assert payload["test"]["ok"] is True
    assert "ECHO:ok" in payload["test"]["output"]

    called = await reg.call(tool_name, {"value": "hello"})
    assert called["ok"] is True
    assert called["output"] == "ECHO:hello"

    tool_path = Path(str(payload.get("path", ""))).expanduser()
    if tool_path.exists():
        tool_path.unlink()


@pytest.mark.asyncio
async def test_create_tool_rejects_dangerous_code(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call(
        "create_tool",
        {
            "name": "tmp_bad_tool",
            "description": "bad",
            "code": "async def handler(params):\n    import os\n    os.system('echo bad')\n    return 'x'\n",
        },
    )
    assert res["ok"] is True
    assert res["output"].startswith("REFUSÉ create_tool:")


@pytest.mark.asyncio
async def test_modify_self_status_returns_json(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call("modify_self", {"action": "status"})
    assert res["ok"] is True
    payload = json.loads(res["output"])
    assert "repo" in payload
    assert "git_dirty" in payload


@pytest.mark.asyncio
async def test_modify_self_sandbox_test_runs_pytest(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    captured = {}

    class _Proc:
        returncode = 0

        async def communicate(self):
            return (b"144 passed", b"")

    async def _fake_create_subprocess_exec(*argv, **kwargs):
        captured["argv"] = argv
        captured["cwd"] = kwargs.get("cwd")
        return _Proc()

    monkeypatch.setattr(tmod.shutil, "copytree", lambda src, dst, ignore=None: None)
    monkeypatch.setattr(tmod.shutil, "rmtree", lambda *args, **kwargs: None)
    monkeypatch.setattr(tmod.asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    reg = get_registry()
    res = await reg.call("modify_self", {"action": "sandbox_test"})
    assert res["ok"] is True
    payload = json.loads(res["output"])
    assert payload["ok"] is True
    assert payload["pytest_rc"] == 0
    assert "-m" in captured["argv"]
    assert "pytest" in captured["argv"]
