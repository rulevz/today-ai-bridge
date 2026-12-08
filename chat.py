"""
Cursor-based chat driver for today.ai (canonical-v1).

Live behaviour (verified against the real API):
  POST /v1/messages            -> 202 receipt, receipt.canonicalMessage.cursor
  GET  /v1/conversations/messages?isMainChat=true&after=<cursor>&limit=N
       -> items created after the cursor; each item carries `cursor`
  GET  /v1/conversations/presentation?isMainChat=true
       -> typing / working state (no token text)
The assistant message lands as one completed snapshot (no token-level stream),
so the bridge emits its text as a small number of deltas.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Iterator

from today_client import (
    TodayAPIError,
    TodayClient,
    _message_text,
    find_conversation_id,
    message_final,
)


@dataclass
class ChatEvent:
    text: str
    final: bool
    message_id: str = ""


def find_cursor(payload: Any) -> str | None:
    """First non-trivial cursor string anywhere in the payload."""
    stack = [payload]
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            cur = node.get("cursor")
            if isinstance(cur, str) and cur:
                return cur
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def iter_items(payload: Any) -> list[dict]:
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [m for m in data["items"] if isinstance(m, dict)]
    return []


@dataclass
class _State:
    conversation_id: str | None
    cursor: str | None
    baseline: dict[str, str] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    done: dict[str, bool] = field(default_factory=dict)
    user_client_id: str | None = None
    started_at: float = 0.0


class TodayChat:
    def __init__(self, client: TodayClient, *, poll_interval: float = 0.8,
                 overall_timeout: float = 240.0, debug_print: bool = False):
        self.client = client
        self.poll_interval = poll_interval
        self.overall_timeout = overall_timeout
        self.debug_print = debug_print

    # ------------------------------------------------------------------
    def _snapshot_baseline(self, conversation_id: str | None) -> dict[str, str]:
        base: dict[str, str] = {}
        try:
            params = {"isMainChat": "true"} if not conversation_id else {"conversationId": conversation_id}
            params["limit"] = 100
            hist = self.client.api("GET", "/v1/conversations/messages", params=params)
            for msg in iter_items(hist):
                if msg.get("role") != "assistant":
                    continue
                mid = str(msg.get("id") or "")
                if mid:
                    base[mid] = _message_text(msg)
        except TodayAPIError as exc:
            if self.debug_print:
                print("[baseline-error]", exc, flush=True)
        return base

    def _list_after(self, conversation_id: str | None, cursor: str | None) -> list[dict]:
        params: dict[str, Any] = {"limit": 50}
        if conversation_id and conversation_id != self._main_id:
            params["conversationId"] = conversation_id
        else:
            params["isMainChat"] = "true"
        if cursor:
            params["after"] = cursor
        out = self.client.api("GET", "/v1/conversations/messages", params=params)
        return iter_items(out)

    def _emit_text(self, text: str) -> Iterator[ChatEvent]:
        """Split a finished answer into a few SSE-friendly deltas."""
        if not text:
            return
        n = 3 if len(text) > 120 else 1
        size = max(1, -(-len(text) // n))  # ceil
        for i in range(0, len(text), size):
            yield ChatEvent(text=text[i:i + size], final=False)

    # ------------------------------------------------------------------
    def stream(self, prompt: str, conversation_id: str | None = None,
               mode: str | None = None) -> Iterator[ChatEvent]:
        cap = None
        try:
            cap = self.client.capabilities()
            self._main_id = (cap.get("data", {}).get("messageCapabilities", {}) or {}).get("mainConversationId")
        except Exception:
            self._main_id = None

        receipt = self.client.send_message(prompt, conversation_id=conversation_id, mode=mode)
        if self.debug_print:
            print("[send]", json.dumps(receipt, ensure_ascii=False)[:1500], flush=True)
        conv = conversation_id or find_conversation_id(receipt) or self._main_id

        state = _State(
            conversation_id=conv,
            cursor=find_cursor(receipt),
            user_client_id=receipt.get("_clientMessageId") if isinstance(receipt, dict) else None,
            started_at=time.time(),
        )
        if not state.cursor:
            # no cursor in receipt: compare against a pre-send snapshot by time
            state.baseline = self._snapshot_baseline(conv)
            state.texts.update(state.baseline)

        if self.debug_print:
            print("[turn] conv=", conv, "cursor=", (state.cursor or "")[:20], flush=True)

        deadline = time.time() + self.overall_timeout
        while time.time() < deadline:
            items = []
            try:
                items = self._list_after(conv, state.cursor)
            except TodayAPIError as exc:
                if self.debug_print:
                    print("[poll-error]", exc, flush=True)
                time.sleep(1.2)
                continue
            if self.debug_print:
                print("[poll]", json.dumps(items, ensure_ascii=False)[:2000], flush=True)

            produced = False
            for msg in items:
                if msg.get("role") != "assistant":
                    continue
                mid = str(msg.get("id") or "")
                if not mid:
                    continue
                text = _message_text(msg)
                if not text:
                    continue
                prev = state.texts.get(mid, "")
                if text != prev:
                    if text.startswith(prev):
                        delta = text[len(prev):]
                    else:
                        delta = text
                    state.texts[mid] = text
                    if delta:
                        produced = True
                        # upstream delivers a finished snapshot; split long first
                        # chunks so clients render progressively
                        if not prev and len(delta) > 160:
                            step = max(1, -(-len(delta) // 3))
                            for i in range(0, len(delta), step):
                                yield ChatEvent(text=delta[i:i + step], final=False, message_id=mid)
                        else:
                            yield ChatEvent(text=delta, final=False, message_id=mid)
                final = message_final(msg)
                if final and not state.done.get(mid):
                    state.done[mid] = True
                    produced = True
                    yield ChatEvent(text="", final=True, message_id=mid)
                elif final:
                    state.done[mid] = True

            if state.texts and all(state.done.get(m, False) for m in state.texts if state.texts[m]):
                return
            if produced:
                continue
            time.sleep(self.poll_interval)
