"""
today.ai client: session-cookie -> JWT -> canonical-v1 chat protocol.

Reverse-engineered from the web bundle (build 74230c6e64044dfb946982a6c96db075):
  - POST https://today.ai/api/token  {audience:"https://api.today.ai", expiresIn:3600}
    -> JSON {"token": "<jwt>", "expiresAt": "..."} or {"data": {...}}
  - https://api.today.ai  (Bearer JWT)
      POST /v1/messages
        { "clientMessageId": "<uuid>",
          "isMainChat": true,
          "body": { "parts": [ {"id": "<uuid>", "type": "text", "text": "..."} ] } }
      GET  /v1/conversations/messages?conversationId=..&afterSequence=..&limit=..
      GET  /v1/conversations/{id}?conversationId=..&afterSequence=..&waitMs=..
  Live assistant text arrives as message snapshots (state in_progress -> completed),
  so the bridge diffs snapshots to build OpenAI deltas.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

import httpx

log = logging.getLogger("today")

WEB_BASE = os.environ.get("TODAY_WEB_BASE", "https://today.ai").rstrip("/")
API_BASE = os.environ.get("TODAY_API_BASE", "https://api.today.ai").rstrip("/")
AUDIENCE = os.environ.get("TODAY_AUDIENCE", API_BASE)
UA = os.environ.get(
    "TODAY_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)


class TodayAuthError(RuntimeError):
    pass


class TodayAPIError(RuntimeError):
    def __init__(self, status: int, body: str, path: str):
        super().__init__(f"{status} {path}: {body[:400]}")
        self.status = status
        self.body = body


@dataclass
class Token:
    value: str
    expires_at_ms: int

    @property
    def fresh(self) -> bool:
        return self.expires_at_ms - 30_000 > int(time.time() * 1000)


def _jwt_exp_ms(token: str) -> int | None:
    try:
        import base64
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.replace("+", "-").replace("/", "_")))
        exp = payload.get("exp")
        return int(exp * 1000) if isinstance(exp, (int, float)) else None
    except Exception:
        return None


def _token_from_payload(body: Any) -> tuple[str | None, int | None]:
    if isinstance(body, str):
        return body, _jwt_exp_ms(body)
    if not isinstance(body, dict):
        return None, None
    data = body.get("data") if isinstance(body.get("data"), dict) else None
    token = body.get("token") or (data or {}).get("token")
    expires = body.get("expiresAt") or (data or {}).get("expiresAt")
    if not isinstance(token, str):
        return None, None
    exp_ms = None
    if isinstance(expires, str):
        try:
            from datetime import datetime
            exp_ms = int(datetime.fromisoformat(expires.replace("Z", "+00:00")).timestamp() * 1000)
        except Exception:
            exp_ms = None
    return token, exp_ms or _jwt_exp_ms(token)


@dataclass
class ChatEvent:
    text: str
    final: bool
    message_id: str = ""
    sequence: int = 0


class TodayClient:
    def __init__(self, cookie: str, device_id: str | None = None):
        self.cookie = cookie.strip()
        self.device_id = device_id or os.environ.get("TODAY_DEVICE_ID") or str(uuid.uuid4())
        self._token: Token | None = None
        self.http = httpx.Client(
            base_url=WEB_BASE,
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0),
            follow_redirects=True,
            headers={
                "User-Agent": UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Origin": WEB_BASE,
                "Referer": WEB_BASE + "/",
            },
        )
        self.api_http = httpx.Client(
            base_url=API_BASE,
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
            follow_redirects=True,
            headers={
                "User-Agent": UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Origin": WEB_BASE,
                "Referer": WEB_BASE + "/",
                "X-Client-Platform": "web",
                "X-Device-Id": self.device_id,
                "X-Timezone": os.environ.get("TZ_NAME", "Asia/Jakarta"),
            },
        )

    # ---------------- auth ----------------
    def mint_token(self) -> Token:
        r = self.http.post(
            "/api/token",
            json={"audience": AUDIENCE, "expiresIn": 3600},
            headers={"Cookie": self.cookie, "Content-Type": "application/json"},
        )
        if r.status_code in (401, 403):
            raise TodayAuthError(
                f"session cookie rejected ({r.status_code}): {r.text[:200]}. "
                "Copy a fresh Cookie header from today.ai while logged in."
            )
        if r.status_code != 200:
            raise TodayAPIError(r.status_code, r.text, "/api/token")
        text = r.text.strip()
        try:
            body = json.loads(text) if text else None
        except json.JSONDecodeError:
            body = text
        token, exp_ms = _token_from_payload(body)
        if not token:
            raise TodayAuthError(f"/api/token returned no token: {text[:200]}")
        self._token = Token(token, exp_ms or int(time.time() * 1000) + 3_600_000)
        return self._token

    def token(self) -> str:
        if self._token is None or not self._token.fresh:
            self.mint_token()
        return self._token.value  # type: ignore[union-attr]

    # ---------------- api ----------------
    def api(self, method: str, path: str, *, params: dict[str, Any] | None = None,
            json_body: Any = None, timeout: float | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
        r = self.api_http.request(
            method, path, params=params, json=json_body, headers=headers,
            timeout=timeout if timeout is not None else self.api_http.timeout,
        )
        if r.status_code == 401:
            # token may have been revoked/expired server-side; retry once
            self._token = None
            headers["Authorization"] = f"Bearer {self.token()}"
            r = self.api_http.request(method, path, params=params, json=json_body, headers=headers)
        if r.status_code >= 400:
            raise TodayAPIError(r.status_code, r.text, path)
        if not r.content:
            return None
        ctype = r.headers.get("content-type", "")
        if "json" in ctype:
            return r.json()
        return r.text

    def me(self) -> Any:
        return self.api("GET", "/v1/users/me")

    def capabilities(self) -> Any:
        return self.api("GET", "/v1/users/me/protocol-capabilities")

    def pricing_status(self) -> Any:
        return self.api("GET", "/v1/pricing/status")

    # ---------------- chat ----------------
    def send_message(self, text: str, *, conversation_id: str | None = None,
                     reply_to: dict | None = None, mode: str | None = None) -> dict:
        client_message_id = str(uuid.uuid4())
        body = {
            "clientMessageId": client_message_id,
            "body": {
                "parts": [
                    {"id": str(uuid.uuid4()), "type": "text", "text": text}
                ]
            },
        }
        if conversation_id:
            body.update({"isMainChat": False, "conversationId": conversation_id})
        else:
            body["isMainChat"] = True
        if reply_to:
            body["replyTo"] = reply_to
        if mode:
            body["mode"] = mode
        payload = self.api("POST", "/v1/messages", json_body=body)
        if isinstance(payload, dict):
            payload.setdefault("_clientMessageId", client_message_id)
        return payload if isinstance(payload, dict) else {"raw": payload, "_clientMessageId": client_message_id}

    def history(self, conversation_id: str, *, after_sequence: int | None = None,
                before_sequence: int | None = None, limit: int = 50) -> Any:
        params: dict[str, Any] = {"conversationId": conversation_id, "limit": limit}
        if after_sequence is not None:
            params["afterSequence"] = after_sequence
        if before_sequence is not None:
            params["beforeSequence"] = before_sequence
        return self.api("GET", "/v1/conversations/messages", params=params)

    def poll_conversation(self, conversation_id: str, *, after_sequence: int | None = None,
                          wait_ms: int = 20_000) -> Any:
        params: dict[str, Any] = {"conversationId": conversation_id, "waitMs": wait_ms}
        if after_sequence is not None:
            params["afterSequence"] = after_sequence
        return self.api(
            "GET", f"/v1/conversations/{conversation_id}", params=params,
            timeout=(wait_ms / 1000.0) + 30,
        )


# --------------------------------------------------------------------------
# payload walking helpers (server envelopes drift; stay tolerant)
# --------------------------------------------------------------------------

def walk_json(node: Any) -> Iterator[Any]:
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk_json(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_json(v)


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _part_text(part: dict) -> str:
    # wire format A (client send): {"type":"text","text":"..."}
    if part.get("type") == "text" and isinstance(part.get("text"), str):
        return part["text"]
    # wire format B (canonical snapshots): {"messageType":"text","content":{"text":"..."}}
    if part.get("messageType") == "text":
        content = part.get("content")
        if isinstance(content, dict):
            text = content.get("text")
            if isinstance(text, str):
                return text
            if isinstance(text, list):
                return "".join(t for t in text if isinstance(t, str))
    return ""


def _message_text(msg: dict) -> str:
    parts = None
    body = msg.get("body")
    if isinstance(body, dict):
        parts = body.get("parts")
    if isinstance(parts, list):
        return "".join(_part_text(p) for p in parts if isinstance(p, dict))
    content = msg.get("content")
    if isinstance(content, str):
        return content
    return ""


def _is_message(node: dict) -> bool:
    if node.get("role") not in ("assistant", "user"):
        return False
    if isinstance(node.get("body"), dict) and isinstance(node["body"].get("parts"), list):
        return True
    return isinstance(node.get("content"), str)


def extract_assistant_messages(payload: Any, conversation_id: str | None) -> list[dict]:
    """Return assistant message dicts, newest last, filtered by conversation."""
    found: dict[str, dict] = {}
    for node in walk_json(payload):
        if not _is_message(node):
            continue
        if node.get("role") != "assistant":
            continue
        cid = node.get("conversationId")
        if conversation_id and isinstance(cid, str) and cid and cid != conversation_id:
            continue
        mid = node.get("id") or node.get("messageId")
        if not isinstance(mid, str) or not mid:
            continue
        score = _int(node.get("sequence")) * 10 + len(_message_text(node))
        prev = found.get(mid)
        if prev is None or score >= _int(prev.get("sequence")) * 10 + len(_message_text(prev)):
            found[mid] = node
    msgs = list(found.values())
    msgs.sort(key=lambda m: (_int(m.get("sequence")), str(m.get("createdAt") or "")))
    return msgs


def find_conversation_id(payload: Any) -> str | None:
    for node in walk_json(payload):
        for key in ("conversationId", "conversation_id"):
            v = node.get(key)
            if isinstance(v, str) and v:
                return v
    return None


def find_max_sequence(payload: Any) -> int:
    best = 0
    for node in walk_json(payload):
        for key in ("sequence", "lastSequence", "cursor"):
            v = node.get(key)
            if isinstance(v, int):
                best = max(best, v)
    return best


def message_final(msg: dict) -> bool:
    if msg.get("isFinal") is True:
        return True
    state = msg.get("state")
    if isinstance(state, str) and state in ("completed", "interrupted", "failed"):
        return True
    status = msg.get("status")
    return isinstance(status, str) and status in ("completed", "done", "failed")


@dataclass
class StreamState:
    conversation_id: str | None = None
    after_sequence: int = 0
    texts: dict[str, str] = field(default_factory=dict)
    finished: dict[str, bool] = field(default_factory=dict)
    started: bool = False


class TodayChat:
    """Turns the canonical-v1 snapshot protocol into a text delta stream."""

    def __init__(self, client: TodayClient, *, poll_wait_ms: int = 15_000,
                 overall_timeout: float = 300.0, debug_print: bool = False):
        self.client = client
        self.poll_wait_ms = poll_wait_ms
        self.overall_timeout = overall_timeout
        self.debug_print = debug_print

    def stream(self, prompt: str, conversation_id: str | None = None) -> Iterator[ChatEvent]:
        receipt = self.client.send_message(prompt, conversation_id=conversation_id)
        if self.debug_print:
            print("[send]", json.dumps(receipt)[:2000], flush=True)
        state = StreamState(conversation_id=conversation_id or find_conversation_id(receipt))
        state.after_sequence = find_max_sequence(receipt)

        # Snapshot pre-existing assistant messages so main-chat history is not
        # replayed as if it were the answer. Their text becomes the diff baseline.
        baseline: dict[str, str] = {}
        if state.conversation_id:
            try:
                hist = self.client.history(state.conversation_id, limit=100)
                for msg in extract_assistant_messages(hist, state.conversation_id):
                    mid = str(msg.get("id") or msg.get("messageId"))
                    baseline[mid] = _message_text(msg)
            except TodayAPIError as exc:
                if self.debug_print:
                    print("[baseline-error]", exc, flush=True)
        state.texts.update(baseline)
        for mid in baseline:
            state.finished[mid] = True

        deadline = time.time() + self.overall_timeout
        idle_rounds = 0
        while time.time() < deadline:
            payload: Any = None
            started = time.time()
            if state.conversation_id:
                try:
                    payload = self.client.poll_conversation(
                        state.conversation_id, after_sequence=state.after_sequence or None,
                        wait_ms=self.poll_wait_ms,
                    )
                except TodayAPIError as exc:
                    if self.debug_print:
                        print("[poll-error]", exc, flush=True)
                    payload = None
                if payload is None:
                    try:
                        payload = self.client.history(
                            state.conversation_id,
                            after_sequence=state.after_sequence or None, limit=100,
                        )
                    except TodayAPIError as exc:
                        if self.debug_print:
                            print("[history-error]", exc, flush=True)
                        time.sleep(1.5)
                        continue
            else:
                time.sleep(1.0)
                continue

            if self.debug_print:
                print("[poll]", json.dumps(payload)[:3000], flush=True)

            msgs = extract_assistant_messages(payload, state.conversation_id)
            if not msgs and state.conversation_id and idle_rounds % 2 == 1:
                # some deployments only expose history; check it when poll is empty
                try:
                    hist = self.client.history(
                        state.conversation_id,
                        after_sequence=state.after_sequence or None, limit=100,
                    )
                    msgs = extract_assistant_messages(hist, state.conversation_id)
                    payload = hist
                except TodayAPIError:
                    pass
            produced = False
            for msg in msgs:
                mid = str(msg.get("id") or msg.get("messageId"))
                text = _message_text(msg)
                prev = state.texts.get(mid, "")
                if text != prev:
                    if text.startswith(prev):
                        delta = text[len(prev):]
                    else:
                        delta = text  # snapshot rewrote itself; resend full text
                    state.texts[mid] = text
                    if delta:
                        produced = True
                        yield ChatEvent(text=delta, final=False, message_id=mid,
                                        sequence=_int(msg.get("sequence")))
                final = message_final(msg)
                if final and not state.finished.get(mid):
                    state.finished[mid] = True
                    produced = True
                    yield ChatEvent(text="", final=True, message_id=mid,
                                    sequence=_int(msg.get("sequence")))
                elif final:
                    state.finished[mid] = True

            new_seq = find_max_sequence(payload)
            if new_seq > state.after_sequence:
                state.after_sequence = new_seq

            have_text = any(v for v in state.texts.values())
            new_ids = [m for m in state.texts if m not in baseline]
            if have_text and new_ids and all(state.finished.get(m) for m in new_ids):
                return
            idle_rounds = 0 if produced else idle_rounds + 1
            # pace fast-returning upstreams; a real long-poll blocks on its own
            if not produced and time.time() - started < 0.3:
                time.sleep(0.8)
            if idle_rounds >= 8 and have_text:
                # nothing moving for a while but we do have text; end defensively
                return
