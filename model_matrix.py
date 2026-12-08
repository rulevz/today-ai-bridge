"""
Probe every today.ai mode/model option through one account, one at a time.

Usage: python3 model_matrix.py [cookie_file]
Prints latency and reply (or the upstream error) per option.
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

from today_client import TodayAPIError, TodayClient, find_conversation_id
from chat import find_cursor

OPTIONS = [
    ("today (default)", "model.deepseek-v4.1-flash"),
    ("today-deepseek", "model.deepseek-v4.1-flash"),
    ("today-glm", "model.glm-5.3"),
    ("today-fast", "mode.fast"),
    ("today-balanced", "mode.balanced"),
    ("today-power", "mode.power"),
]


def message_text(msg: dict) -> str:
    parts = msg.get("body", {}).get("parts") or []
    out = []
    for p in parts:
        c = p.get("content")
        if isinstance(c, dict) and isinstance(c.get("text"), str):
            out.append(c["text"])
    return "".join(out)


def run(tc: TodayClient, label: str, mode: str) -> dict:
    body = {
        "clientMessageId": str(uuid.uuid4()),
        "isMainChat": True,
        "body": {"parts": [{"id": str(uuid.uuid4()), "type": "text",
                            "text": f"Model check [{label}]: balas satu kata OK."}]},
        "mode": mode,
    }
    t0 = time.time()
    try:
        receipt = tc.api("POST", "/v1/messages", json_body=body)
    except TodayAPIError as exc:
        return {"label": label, "mode": mode, "ok": False, "sent_ms": int((time.time()-t0)*1000),
                "error": f"{exc.status} {str(exc.body)[:160]}"}
    conv, cur = find_conversation_id(receipt), find_cursor(receipt)
    deadline = time.time() + 75
    while time.time() < deadline:
        time.sleep(1.5)
        try:
            items = tc.api("GET", "/v1/conversations/messages",
                           params={"isMainChat": "true", "after": cur, "limit": 10})["data"]["items"]
        except TodayAPIError as exc:
            return {"label": label, "mode": mode, "ok": False,
                    "error": f"poll {exc.status} {str(exc.body)[:120]}"}
        done = [m for m in items if m.get("role") == "assistant" and m.get("state") == "completed"]
        if done:
            return {"label": label, "mode": mode, "ok": True,
                    "ms": int((time.time()-t0)*1000), "reply": message_text(done[-1])[:120]}
    return {"label": label, "mode": mode, "ok": False, "error": "timeout"}


def main() -> None:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "/root/.today_cookies/account-01.txt")
    tc = TodayClient(path.read_text().strip())
    me = tc.me()
    print("account:", me.get("account", {}).get("email"), "| plan:", (me.get("pricingStatus") or {}).get("plan"))
    results = []
    for label, mode in OPTIONS:
        r = run(tc, label, mode)
        results.append(r)
        if r["ok"]:
            print(f"{label:18} OK   {r['ms']:>6} ms  reply={r['reply']!r}")
        else:
            print(f"{label:18} FAIL {r.get('error')}")
        time.sleep(1)
    Path("/tmp/model_matrix.json").write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
