#!/usr/bin/env python3
"""
Proxy Ollama → Groq
Simule l'API Ollama (/api/tags, /api/generate, /api/chat)
en appelant l'API Groq (OpenAI-compatible).

Usage:
    python groq_proxy.py          # lance sur port 11434
    python orion.py               # Orion se connecte automatiquement
"""
import os
import json
import logging
import asyncio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn

logger = logging.getLogger("groq_proxy")

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_BASE    = "https://api.groq.com/openai/v1"
PROXY_PORT   = int(os.environ.get("PROXY_PORT", 11434))

# Modèles Ollama → Groq
MODEL_MAP: dict[str, str] = {
    "llama3.2:3b":       "llama-3.2-3b-preview",
    "llama3.2":          "llama-3.2-3b-preview",
    "llama3:latest":     "llama3-8b-8192",
    "llama3":            "llama3-8b-8192",
    "llama3.1:8b":       "llama-3.1-8b-instant",
    "llama3.1":          "llama-3.1-8b-instant",
    "gemma:7b":          "gemma2-9b-it",
    "gemma:2b":          "gemma2-9b-it",
    "gemma2:9b":         "gemma2-9b-it",
    "codellama:latest":  "llama3-8b-8192",
    "codellama":         "llama3-8b-8192",
    "mistral:latest":    "mixtral-8x7b-32768",
    "mistral":           "mixtral-8x7b-32768",
    "qwen2.5:14b":       "llama-3.1-8b-instant",
    "qwen2.5:7b":        "llama-3.1-8b-instant",
    "qwen2.5":           "llama-3.1-8b-instant",
    "llava:7b":          "llama-3.1-8b-instant",  # vision non supporté → fallback
    "llava":             "llama-3.1-8b-instant",
}

FAKE_MODELS = list(MODEL_MAP.keys())

app = FastAPI(title="Groq/Ollama Proxy")


def resolve(name: str) -> str:
    """Résout un nom de modèle Ollama vers Groq."""
    if name in MODEL_MAP:
        return MODEL_MAP[name]
    base = name.split(":")[0]
    return MODEL_MAP.get(base, "llama-3.1-8b-instant")


def groq_headers() -> dict:
    return {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }


def options_to_groq(options: dict | None) -> dict:
    """Convertit les options Ollama en paramètres Groq."""
    params = {}
    if not options:
        return params
    if "num_predict" in options:
        params["max_tokens"] = options["num_predict"]
    if "temperature" in options:
        params["temperature"] = options["temperature"]
    if "top_p" in options:
        params["top_p"] = options["top_p"]
    return params


def parse_tool_calls(groq_tool_calls: list) -> list:
    """Convertit les tool_calls Groq (arguments JSON string) → Ollama (arguments dict)."""
    result = []
    for tc in groq_tool_calls:
        fn = tc.get("function", {})
        args = fn.get("arguments", "{}")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        result.append({"function": {"name": fn.get("name", ""), "arguments": args}})
    return result


# ─── GET /api/tags ────────────────────────────────────────────────────────────

@app.get("/api/tags")
async def list_models():
    return {"models": [{"name": m, "size": 0, "digest": "", "details": {}} for m in FAKE_MODELS]}


# ─── POST /api/generate ───────────────────────────────────────────────────────

@app.post("/api/generate")
async def generate(request: Request):
    body     = await request.json()
    model    = body.get("model", "llama3.2:3b")
    prompt   = body.get("prompt", "")
    stream   = body.get("stream", True)
    options  = body.get("options")

    groq_model = resolve(model)
    payload = {
        "model":    groq_model,
        "messages": [{"role": "user", "content": prompt}],
        "stream":   True,
        **options_to_groq(options),
    }

    async def event_stream():
        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream("POST", f"{GROQ_BASE}/chat/completions",
                                     headers=groq_headers(), json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        yield json.dumps({"model": model, "response": "", "done": True}) + "\n"
                        return
                    try:
                        chunk   = json.loads(data)
                        content = chunk["choices"][0]["delta"].get("content") or ""
                        done    = chunk["choices"][0].get("finish_reason") is not None
                        yield json.dumps({"model": model, "response": content, "done": done}) + "\n"
                    except Exception as exc:
                        logger.warning("groq_proxy generate: chunk parse error: %s", exc)

    if stream:
        return StreamingResponse(event_stream(), media_type="application/x-ndjson")

    # Non-streaming : collecte tout
    full = ""
    async for chunk in event_stream():
        try:
            d = json.loads(chunk)
            full += d.get("response", "")
        except Exception as exc:
            logger.warning("groq_proxy generate non-stream: collect error: %s", exc)
    return JSONResponse({"model": model, "response": full, "done": True})


# ─── POST /api/chat ───────────────────────────────────────────────────────────

@app.post("/api/chat")
async def chat(request: Request):
    body     = await request.json()
    model    = body.get("model", "llama3.2:3b")
    messages = body.get("messages", [])
    tools    = body.get("tools")
    stream   = body.get("stream", True)
    options  = body.get("options")

    groq_model = resolve(model)

    # Nettoyage messages : Groq n'accepte pas content=None
    clean_msgs = []
    for msg in messages:
        role    = msg.get("role", "user")
        content = msg.get("content") or ""
        tc      = msg.get("tool_calls")
        if tc:
            clean_msgs.append({"role": role, "content": content, "tool_calls": tc})
        else:
            clean_msgs.append({"role": role, "content": content})

    payload: dict = {
        "model":    groq_model,
        "messages": clean_msgs,
        "stream":   True,
        **options_to_groq(options),
    }
    if tools:
        payload["tools"] = tools

    async def chat_stream():
        content_buf    = []
        tool_calls_buf: dict[int, dict] = {}

        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream("POST", f"{GROQ_BASE}/chat/completions",
                                     headers=groq_headers(), json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        # Chunk final avec tool_calls si présents
                        ollama_tc = parse_tool_calls([
                            tc for tc in tool_calls_buf.values()
                        ]) if tool_calls_buf else None
                        final_msg: dict = {"role": "assistant", "content": "".join(content_buf)}
                        if ollama_tc:
                            final_msg["tool_calls"] = ollama_tc
                        yield json.dumps({"model": model, "message": final_msg, "done": True}) + "\n"
                        return
                    try:
                        chunk  = json.loads(data)
                        delta  = chunk["choices"][0].get("delta", {})

                        # Contenu texte
                        text = delta.get("content") or ""
                        if text:
                            content_buf.append(text)
                            yield json.dumps({
                                "model":   model,
                                "message": {"role": "assistant", "content": text},
                                "done":    False,
                            }) + "\n"

                        # Tool calls (agrégation par index)
                        for gtc in (delta.get("tool_calls") or []):
                            idx = gtc.get("index", 0)
                            if idx not in tool_calls_buf:
                                tool_calls_buf[idx] = {"function": {"name": "", "arguments": ""}}
                            fn = gtc.get("function", {})
                            tool_calls_buf[idx]["function"]["name"]      += fn.get("name") or ""
                            tool_calls_buf[idx]["function"]["arguments"] += fn.get("arguments") or ""

                    except Exception as exc:
                        logger.warning("groq_proxy chat: chunk parse error: %s", exc)

    return StreamingResponse(chat_stream(), media_type="application/x-ndjson")


# ─── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not GROQ_API_KEY:
        print("ERREUR : GROQ_API_KEY manquant dans l'environnement")
        raise SystemExit(1)
    print(f"Groq proxy → http://127.0.0.1:{PROXY_PORT}")
    print(f"Clé Groq   : {GROQ_API_KEY[:8]}...")
    print()
    uvicorn.run(app, host="127.0.0.1", port=PROXY_PORT, log_level="warning")
