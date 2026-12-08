"""
OpenAI-compatible bridge for today.ai  ->  http://127.0.0.1:8788/v1

Auth: export a logged-in today.ai Cookie header:
    export TODAY_COOKIE='better-auth.session_token=...; ...'
    # or: export TODAY_COOKIE_FILE=~/.today_cookie

Run:
    python3 server.py            # uvicorn app:app --port 8788

Endpoints:
    GET  /health
    GET  /v1/models
    POST /v1/chat/completions   (stream + non-stream)
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from today_client import (
    TodayAPIError,
    TodayAuthError,
    TodayClient,
)
from chat import TodayChat

log = logging.getLogger("today.bridge")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BRIDGE_MODEL = os.environ.get("TODAY_MODEL_NAME", "today")
BRIDGE_KEY = os.environ.get("BRIDGE_API_KEY", "").strip()  # optional client-side key

app = FastAPI(title="today.ai bridge", version="1.0")


def load_cookie() -> str:
    cookie = os.environ.get("TODAY_COOKIE", "").strip()
    if not cookie:
        path = os.environ.get("TODAY_COOKIE_FILE", "").strip()
        if path:
            p = Path(os.path.expanduser(path))
            if p.exists():
                cookie = p.read_text().strip()
    if not cookie:
        raise HTTPException(
            status_code=503,
            detail="TODAY_COOKIE not configured. Log in at https://today.ai, copy the Cookie "
                   "request header, then export TODAY_COOKIE or write it to TODAY_COOKIE_FILE.",
        )
    return cookie


def client() -> TodayClient:
    return TodayClient(load_cookie())


def check_bridge_key(authorization: str | None) -> None:
    if not BRIDGE_KEY:
        return
    got = (authorization or "").removeprefix("Bearer ").strip()
    if got != BRIDGE_KEY:
        raise HTTPException(status_code=401, detail="invalid bridge api key")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "upstream": "today.ai"}


@app.get("/v1/models")
def models(authorization: str | None = Header(default=None)) -> dict:
    check_bridge_key(authorization)
    return {
        "object": "list",
        "data": [
            {
                "id": BRIDGE_MODEL,
                "object": "model",
                "created": 1735689600,
                "owned_by": "today.ai",
            }
        ],
    }


def _openai_chunk(cid: str, created: int, delta: dict, finish: str | None = None) -> str:
    payload = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": BRIDGE_MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _flatten_prompt(messages: list[dict]) -> str:
    if not messages:
        return ""
    if len(messages) == 1 and messages[0].get("role") == "user":
        content = messages[0].get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") in (None, "text")
            ).strip()
    lines = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content")
        if isinstance(content, list):
            content = "\n".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") in (None, "text")
            )
        if not isinstance(content, str):
            continue
        label = {"system": "System", "assistant": "Assistant", "user": "User"}.get(role, role.title())
        lines.append(f"{label}: {content}")
    return "\n\n".join(lines).strip()


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    authorization = request.headers.get("authorization")
    check_bridge_key(authorization)
    body = await request.json()
    messages = body.get("messages") or []
    stream = bool(body.get("stream"))
    prompt = _flatten_prompt(messages)
    if not prompt:
        raise HTTPException(status_code=400, detail="messages must contain user text")
    conversation_id = (body.get("conversation_id") or body.get("user") or None)
    if isinstance(conversation_id, str) and not conversation_id.strip():
        conversation_id = None

    try:
        tc = TodayClient(load_cookie())
        chat = TodayChat(tc, debug_print=os.environ.get("TODAY_DEBUG") == "1")
    except HTTPException:
        raise
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=502, detail=f"upstream init failed: {exc}")

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if not stream:
        parts: list[str] = []
        try:
            for event in chat.stream(prompt, conversation_id=conversation_id):
                if event.text:
                    parts.append(event.text)
        except TodayAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except TodayAPIError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        text = "".join(parts)
        return JSONResponse({
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "model": BRIDGE_MODEL,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    def gen() -> Iterator[str]:
        yield _openai_chunk(cid, created, {"role": "assistant", "content": ""})
        try:
            for event in chat.stream(prompt, conversation_id=conversation_id):
                if event.text:
                    yield _openai_chunk(cid, created, {"content": event.text})
            yield _openai_chunk(cid, created, {}, finish="stop")
        except (TodayAuthError, TodayAPIError) as exc:
            err = {"error": {"message": str(exc), "type": "upstream_error"}}
            yield f"data: {json.dumps(err)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("BRIDGE_HOST", "127.0.0.1"),
                port=int(os.environ.get("BRIDGE_PORT", "8789")))
