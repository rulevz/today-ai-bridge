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
from pool import get_pool
from metrics import record_error, record_success, snapshot as metrics_snapshot

log = logging.getLogger("today.bridge")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BRIDGE_MODEL = os.environ.get("TODAY_MODEL_NAME", "today")
BRIDGE_KEY = os.environ.get("BRIDGE_API_KEY", "").strip()  # optional client-side key

# today.ai "model options": mode.* routing plus explicit models.
# FORCE_MODE pins every request to one model; empty string restores per-id mapping.
DEFAULT_MODE = os.environ.get("TODAY_DEFAULT_MODE", "model.deepseek-v4.1-flash")
FORCE_MODE = os.environ.get("TODAY_FORCE_MODE", "model.deepseek-v4.1-flash")
MODEL_SUFFIX_MODES = {
    "": DEFAULT_MODE,
    "-deepseek": "model.deepseek-v4.1-flash",
    "-glm": "model.glm-5.3",
    "-fast": "mode.fast",
    "-balanced": "mode.balanced",
    "-power": "mode.power",
}


def resolve_model(requested: str | None) -> tuple[str, str | None]:
    """Map an OpenAI model id to (echo id, today.ai mode)."""
    name = (requested or BRIDGE_MODEL).strip()
    if "/" in name:  # strip a gateway prefix such as today/today-fast
        name = name.rsplit("/", 1)[-1]
    if FORCE_MODE:
        return name, FORCE_MODE
    suffix = name[len(BRIDGE_MODEL):] if name.startswith(BRIDGE_MODEL) else ""
    return name, MODEL_SUFFIX_MODES.get(suffix)

app = FastAPI(title="today.ai bridge", version="1.0")


def _require_pool() -> None:
    pool = get_pool()
    if pool.alive() == 0:
        raise HTTPException(
            status_code=503,
            detail="No valid today.ai cookie. Add a logged-in Cookie header to "
                   "TODAY_COOKIE_DIR (one *.txt per account) or TODAY_COOKIE_FILE.",
        )


def _iter_events(prompt: str, conversation_id: str | None,
                 mode: str | None = None) -> Iterator:
    """Yield ChatEvents, failing over to the next pool cookie before first text."""
    pool = get_pool()
    debug = os.environ.get("TODAY_DEBUG") == "1"
    last_error: Exception | None = None
    for tc in pool.candidates():
        emitted = False
        try:
            for event in TodayChat(tc, debug_print=debug).stream(
                    prompt, conversation_id=conversation_id, mode=mode):
                emitted = True
                yield event
            record_success(tc.cookie)
            return
        except TodayAuthError as exc:
            record_error(tc.cookie, "auth")
            pool.mark_dead(tc)
            last_error = exc
            if emitted:
                raise
            continue
        except TodayAPIError as exc:
            if not emitted and exc.status in (402, 403, 429):
                record_error(tc.cookie, f"http_{exc.status}")
                pool.mark_limited(tc, 1800)
                last_error = exc
                continue
            raise
    if last_error is not None:
        raise last_error
    raise TodayAuthError("all cookies rejected by today.ai")


def check_bridge_key(authorization: str | None) -> None:
    if not BRIDGE_KEY:
        return
    got = (authorization or "").removeprefix("Bearer ").strip()
    if got != BRIDGE_KEY:
        raise HTTPException(status_code=401, detail="invalid bridge api key")


@app.get("/health")
def health() -> dict:
    pool = get_pool()
    return {"status": "ok", "upstream": "today.ai",
            "cookies_total": pool.size(), "cookies_alive": pool.alive()}


@app.get("/metrics")
def metrics_endpoint() -> dict:
    return metrics_snapshot()


@app.get("/v1/models")
def models(authorization: str | None = Header(default=None)) -> dict:
    check_bridge_key(authorization)
    ids = [BRIDGE_MODEL] + [BRIDGE_MODEL + s for s in MODEL_SUFFIX_MODES if s]
    return {
        "object": "list",
        "data": [
            {
                "id": mid,
                "object": "model",
                "created": 1735689600,
                "owned_by": "today.ai",
            }
            for mid in ids
        ],
    }


def _openai_chunk(cid: str, created: int, delta: dict, finish: str | None = None,
                  model: str | None = None) -> str:
    payload = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model or BRIDGE_MODEL,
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
    model_id, mode = resolve_model(body.get("model"))
    if not prompt:
        raise HTTPException(status_code=400, detail="messages must contain user text")
    conversation_id = (body.get("conversation_id") or body.get("user") or None)
    if isinstance(conversation_id, str) and not conversation_id.strip():
        conversation_id = None

    _require_pool()

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if not stream:
        parts: list[str] = []
        try:
            for event in _iter_events(prompt, conversation_id, mode=mode):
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
            "model": model_id,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    def gen() -> Iterator[str]:
        yield _openai_chunk(cid, created, {"role": "assistant", "content": ""}, model=model_id)
        try:
            for event in _iter_events(prompt, conversation_id, mode=mode):
                if event.text:
                    yield _openai_chunk(cid, created, {"content": event.text}, model=model_id)
            yield _openai_chunk(cid, created, {}, finish="stop", model=model_id)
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
