"""
Local mock of the today.ai protocol, used to test the bridge without an account.
Run: uvicorn mock_today:app --port 9788
"""
from __future__ import annotations

import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()
START = time.time()
CONV = "conv-mock-1"
FULL = "Halo! Ini mock today.ai. Bridge jalan."
STATE = {"conv": CONV, "created": 0, "seq": 0, "message_id": "msg-assistant-1", "started": 0.0}


@app.post("/api/token")
async def token(request: Request):
    if "mock_session" not in (request.headers.get("cookie") or ""):
        return JSONResponse({"message": "unauthorized"}, status_code=401)
    return {"token": "header." + "eyJleHAiOjk5OTk5OTk5OTl9" + ".sig",
            "expiresAt": "2030-01-01T00:00:00.000Z"}


@app.get("/health")
async def health():
    return {"status": "ok", "service": "api-gateway"}


@app.post("/v1/messages")
async def messages(request: Request):
    if not (request.headers.get("authorization") or "").startswith("Bearer "):
        return JSONResponse({"message": "Missing or invalid Authorization header"}, status_code=401)
    body = await request.json()
    text = ""
    for part in body.get("body", {}).get("parts", []):
        if part.get("type") == "text":
            text += part.get("text", "")
    STATE["seq"] += 1
    STATE["turns"] = STATE.get("turns", 0) + 1
    STATE["started"] = time.time()
    STATE["user_cursor"] = f"cur-user-{STATE['turns']}"
    STATE["message_id"] = f"msg-assistant-{STATE['turns']}"
    return {
        "threadId": f"thread-{STATE['turns']}",
        "messageId": f"msg-user-{STATE['turns']}",
        "clientMessageId": body.get("clientMessageId"),
        "createdAt": "2026-12-08T00:00:00.000Z",
        "isDuplicate": False,
        "canonicalMessage": {
            "id": f"msg-user-{STATE['turns']}", "conversationId": CONV,
            "threadId": f"thread-{STATE['turns']}", "cursor": STATE["user_cursor"],
            "role": "user", "state": "completed", "isFinal": True,
            "createdAt": "2026-12-08T00:00:00.000Z",
            "body": {"parts": [{"messageType": "text", "content": {"text": text}}]},
        },
    }


@app.get("/v1/conversations/{conversation_id}/legacy-poll")
async def poll(conversation_id: str, request: Request):
    if not (request.headers.get("authorization") or "").startswith("Bearer "):
        return JSONResponse({"message": "Missing or invalid Authorization header"}, status_code=401)
    if conversation_id != CONV:
        return JSONResponse({"message": "not found"}, status_code=404)
    elapsed = time.time() - STATE["started"] if STATE["started"] else 0
    # stream the answer: 40% after 1s, 80% after 2s, final after 3s
    if elapsed < 1:
        text, final = "", False
    elif elapsed < 2:
        text, final = FULL[: len(FULL) // 2], False
    elif elapsed < 3:
        text, final = FULL[: len(FULL) * 4 // 5], False
    else:
        text, final = FULL, True
    msg = {
        "id": STATE["message_id"], "conversationId": CONV, "threadId": "thread-1",
        "sequence": STATE["seq"], "role": "assistant",
        "state": "completed" if final else "in_progress", "isFinal": final,
        "createdAt": "2026-12-08T00:00:01.000Z",
        "body": {"parts": [{"id": "ap1", "type": "text", "text": text}]},
    }
    return {"data": {"conversationId": CONV, "messages": [msg], "lastSequence": STATE["seq"]}}


@app.get("/v1/conversations/messages")
async def history(request: Request, isMainChat: str = "", after: str = "", limit: int = 50):
    if not (request.headers.get("authorization") or "").startswith("Bearer "):
        return JSONResponse({"message": "Missing or invalid Authorization header"}, status_code=401)
    if not after:
        return {"success": True, "data": {"items": [], "paging": {"hasMore": False}}}
    elapsed = time.time() - STATE["started"] if STATE["started"] else 0
    if elapsed < 1.5:
        items = []
    elif elapsed < 3:
        items = [{
            "id": STATE["message_id"], "conversationId": CONV,
            "threadId": "thread-1", "cursor": "cur-assistant", "role": "assistant",
            "state": "in_progress", "isFinal": False,
            "createdAt": "2026-12-08T00:00:01.000Z",
            "body": {"parts": [{"messageType": "text", "content": {"text": FULL[: len(FULL) // 2]}}]},
        }]
    else:
        items = [{
            "id": STATE["message_id"], "conversationId": CONV,
            "threadId": "thread-1", "cursor": "cur-assistant", "role": "assistant",
            "state": "completed", "isFinal": True,
            "createdAt": "2026-12-08T00:00:01.000Z",
            "body": {"parts": [{"messageType": "text", "content": {"text": FULL}}]},
        }]
    return {"success": True, "data": {"items": items, "paging": {"hasMore": False}}}


@app.get("/v1/users/me")
async def me():
    return {"data": {"id": "mock-user", "email": "mock@example.com"}}


@app.get("/v1/users/me/protocol-capabilities")
async def caps():
    return {"data": {
        "architecture": "canonical",
        "messageCapabilities": {
            "messageProtocolVersion": "canonical-v1",
            "authSubject": "mock-user",
            "mainConversationId": CONV,
            "supportsTypedBody": True,
            "supportsSequencePull": True,
            "supportsLongPoll": False,
            "longPollWaitMaxMs": 25000,
            "supportsAtomicCardContinuation": False,
        },
    }}


@app.get("/v1/pricing/status")
async def pricing():
    return {"data": {"plan": "free"}}
