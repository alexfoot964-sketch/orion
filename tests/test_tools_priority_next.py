import asyncio
import json
import hashlib
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_run_code_executes_python(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call("run_code", {"code": "print('ok-run-code')"})
    assert res["ok"] is True
    payload = json.loads(res["output"])
    assert payload["rc"] == 0
    assert "ok-run-code" in payload["stdout"]


@pytest.mark.asyncio
async def test_run_code_blocks_forbidden_patterns(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call("run_code", {"code": "import os\nos.system('echo nope')"})
    assert res["ok"] is True
    assert res["output"].startswith("REFUSÉ run_code:")


@pytest.mark.asyncio
async def test_system_info_returns_json():
    from agent.tools import get_registry

    reg = get_registry()
    res = await reg.call("system_info", {})
    assert res["ok"] is True
    if res["output"].startswith("ERREUR: psutil non installé"):
        assert "psutil" in res["output"]
        return
    payload = json.loads(res["output"])
    assert "cpu" in payload
    assert "ram" in payload
    assert "disk_home" in payload


@pytest.mark.asyncio
async def test_email_returns_clear_error_without_env(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    monkeypatch.setenv("EMAIL_IMAP_HOST", "")
    monkeypatch.setenv("EMAIL_HOST", "")
    monkeypatch.setenv("EMAIL_USER", "")
    monkeypatch.setenv("EMAIL_PASSWORD", "")
    reg = get_registry()
    res = await reg.call("email", {"action": "list"})
    assert res["ok"] is True
    assert "EMAIL_IMAP_HOST/EMAIL_USER/EMAIL_PASSWORD" in res["output"]


def test_registry_contains_new_priority_tools():
    from agent.tools import get_registry

    tools = {t["name"] for t in get_registry().list_available()}
    assert "run_code" in tools
    assert "system_info" in tools
    assert "email" in tools


@pytest.mark.asyncio
async def test_web_search_returns_urls_and_snippets(monkeypatch):
    import agent.tools as tmod

    html_payload = """
    <html><body>
      <a class="result__a" href="https://example.com/orion">Orion Project</a>
      <a class="result__snippet">Assistant local FastAPI avec agents outillés</a>
    </body></html>
    """

    class _Resp:
        def __init__(self, text: str):
            self.text = text

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _url, headers=None):
            return _Resp(html_payload)

    monkeypatch.setattr(tmod.httpx, "AsyncClient", lambda timeout=15, follow_redirects=True: _Client())
    out = await tmod._tool_web_search({"query": "orion assistant"})
    assert "URL: https://example.com/orion" in out
    assert "Snippet: Assistant local FastAPI avec agents outillés" in out


@pytest.mark.asyncio
async def test_deep_search_supports_max_sources_alias(monkeypatch):
    import agent.tools as tmod

    calls = []

    async def _fake_search(_params):
        return "URL: https://example.com/a\nURL: https://example.com/b"

    async def _fake_browse(params):
        calls.append(params["url"])
        return "PAGE CONTENT"

    monkeypatch.setattr(tmod, "_tool_web_search", _fake_search)
    monkeypatch.setattr(tmod, "_tool_browse_web", _fake_browse)
    out = await tmod._tool_deep_search({"query": "x", "max_sources": 1})
    assert calls == ["https://example.com/a"]
    assert "--- https://example.com/a ---" in out


@pytest.mark.asyncio
async def test_screenshot_rejects_path_outside_authorized_dir(monkeypatch):
    from agent.tools import get_registry

    reg = get_registry()
    res = await reg.call("screenshot", {"save_path": "/tmp/escape.png"})
    assert res["ok"] is True
    assert res["output"].startswith("ERREUR screenshot: chemin screenshot hors dossier autorisé")


@pytest.mark.asyncio
async def test_compress_unzip_blocks_path_traversal(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    base = Path.home() / "Orion" / "data" / "tmp" / f"pytest_zip_slip_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    zip_path = base / "evil.zip"
    out_dir = base / "out"
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("../escape.txt", "bad")
        res = await reg.call(
            "compress",
            {"action": "unzip", "path": str(zip_path), "dest": str(out_dir)},
        )
        assert res["ok"] is True
        assert res["output"].startswith("REFUSÉ unzip: archive contient un chemin hors destination")
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.asyncio
async def test_download_refuses_localhost(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    target = Path.home() / "Orion" / "data" / "tmp" / "dl_test_localhost.txt"
    res = await reg.call(
        "download",
        {"url": "http://127.0.0.1:11434/api/tags", "save_path": str(target)},
    )
    assert res["ok"] is True
    assert res["output"].startswith("REFUSÉ download:")


@pytest.mark.asyncio
async def test_download_rejects_path_outside_home(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    reg = get_registry()
    res = await reg.call(
        "download",
        {"url": "https://example.com", "save_path": "/tmp/dl_outside_home.txt"},
    )
    assert res["ok"] is True
    assert res["output"] == "REFUSÉ: chemin hors $HOME"


@pytest.mark.asyncio
async def test_git_add_handles_list_files(monkeypatch):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)
    captured = {}

    class _Proc:
        returncode = 0

        async def communicate(self):
            return (b"", b"")

    async def _fake_create_subprocess_exec(*argv, **kwargs):
        captured["argv"] = argv
        captured["cwd"] = kwargs.get("cwd")
        return _Proc()

    monkeypatch.setattr(tmod.asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    reg = get_registry()
    repo = Path.home() / "Orion"
    res = await reg.call(
        "git",
        {"action": "add", "repo_path": str(repo), "files": ["a.txt", "b.txt"]},
    )
    assert res["ok"] is True
    assert captured["argv"][:4] == ("git", "add", "a.txt", "b.txt")
    assert captured["cwd"] == str(repo)


@pytest.mark.asyncio
async def test_watch_url_stores_stable_sha256_hash(monkeypatch, tmp_path):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "_WATCH_STATE_FILE", tmp_path / "agent_state.json")
    monkeypatch.setattr(tmod, "ORION_AGENT_ALLOW_UNSAFE_TOOLS", True)

    body = "hello-watch-url"

    class _Resp:
        def __init__(self, text: str):
            self.text = text

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, _url, headers=None):
            return _Resp(body)

    monkeypatch.setattr(tmod.httpx, "AsyncClient", lambda timeout=10, follow_redirects=True: _Client())
    reg = get_registry()
    res = await reg.call("watch", {"target": "url", "url": "https://example.com"})
    assert res["ok"] is True
    assert "Surveillance" in res["output"]

    state = json.loads((tmp_path / "agent_state.json").read_text(encoding="utf-8"))
    assert len(state) == 1
    watch = next(iter(state.values()))
    assert watch["last_hash"] == hashlib.sha256(body.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_agent_state_atomic_setter_preserves_concurrent_keys(monkeypatch, tmp_path):
    import agent.tools as tmod

    monkeypatch.setattr(tmod, "_WATCH_STATE_FILE", tmp_path / "agent_state.json")

    await asyncio.gather(
        *(tmod._set_agent_state_key_async(f"k{i}", i) for i in range(40))
    )
    state = await tmod._read_agent_state_async()
    for i in range(40):
        assert state.get(f"k{i}") == i


@pytest.mark.asyncio
async def test_watch_action_add_list_remove_roundtrip(monkeypatch, tmp_path):
    import agent.tools as tmod
    from agent.tools import get_registry

    monkeypatch.setattr(tmod, "_WATCH_STATE_FILE", tmp_path / "agent_state.json")
    reg = get_registry()

    add = await reg.call(
        "watch",
        {"action": "add", "target": "process", "name": "sshd", "label": "daemon"},
    )
    assert add["ok"] is True
    assert "Surveillance process" in add["output"]

    listed = await reg.call("watch", {"action": "list"})
    assert listed["ok"] is True
    payload = json.loads(listed["output"])
    assert payload["count"] == 1
    assert payload["watches"][0]["type"] == "process"
    assert payload["watches"][0]["name"] == "sshd"
    assert payload["watches"][0]["label"] == "daemon"
    watch_id = payload["watches"][0]["id"]

    removed = await reg.call("watch", {"action": "remove", "watch_id": watch_id})
    assert removed["ok"] is True
    rm_payload = json.loads(removed["output"])
    assert rm_payload["removed"] is True
    assert rm_payload["watch_id"] == watch_id

    listed2 = await reg.call("watch", {"action": "list"})
    assert listed2["ok"] is True
    payload2 = json.loads(listed2["output"])
    assert payload2["count"] == 0
