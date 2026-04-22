"""
application/execute_dispatch.py — orchestration des modes /execute.

Module pur application:
- décide du mode effectif
- appelle les dépendances injectées (chat/capability/agent)
- normalise le payload de réponse
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict

from fastapi import HTTPException, Request


@dataclass(frozen=True)
class ExecuteDispatchDeps:
    chat_process: Callable[[str, str, bool], Awaitable[Dict[str, Any]]]
    capability_run: Callable[[Any, Request, str], Awaitable[Dict[str, Any]]]
    agent_run: Callable[[Any, Request, str], Awaitable[Dict[str, Any]]]
    enforce_sensitive_rate_limit: Callable[[Request], Awaitable[None]]
    enforce_sensitive_budget: Callable[[Request], Awaitable[None]]
    make_capability_request: Callable[[Any, str], Any]
    make_agent_request: Callable[[Any], Any]


@dataclass(frozen=True)
class ExecuteStreamDispatchDeps:
    chat_stream: Callable[[str, str], Awaitable[Any]]


async def dispatch_execute(
    req: Any,
    request: Request,
    x_orion_approval: str,
    deps: ExecuteDispatchDeps,
) -> Dict[str, Any]:
    mode = str((getattr(req, "mode", "auto") or "auto")).strip().lower()
    result: Dict[str, Any]
    mode_effective = mode

    if mode == "chat":
        result = await deps.chat_process(req.session_id, req.prompt, False)
    elif mode == "exec":
        result = await deps.chat_process(req.session_id, req.prompt, True)
    elif mode in {"auto", "capability"}:
        cap_req = deps.make_capability_request(req, mode)
        result = await deps.capability_run(cap_req, request, x_orion_approval.strip())
        mode_effective = "capability"
    elif mode == "agent":
        await deps.enforce_sensitive_rate_limit(request)
        await deps.enforce_sensitive_budget(request)
        agent_req = deps.make_agent_request(req)
        result = await deps.agent_run(agent_req, request, x_orion_approval.strip())
    else:
        raise HTTPException(400, "mode invalide")

    payload: Dict[str, Any] = {
        "session_id": req.session_id,
        "mode_requested": mode,
        "mode_effective": mode_effective,
        "result": result,
    }
    for key, value in result.items():
        if key not in payload:
            payload[key] = value
    return payload


async def dispatch_execute_stream(
    req: Any,
    deps: ExecuteStreamDispatchDeps,
) -> Any:
    mode = str((getattr(req, "mode", "auto") or "auto")).strip().lower()
    if mode not in {"auto", "chat"}:
        raise HTTPException(400, "mode invalide")
    return await deps.chat_stream(req.session_id, req.prompt)

