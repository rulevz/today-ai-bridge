"""
Complete today.ai onboarding for a fresh (OTP-created) account.

Verified flow:
    POST /v1/onboarding/v2/steps/user-name     {"preferredName": "..."}
    POST /v1/onboarding/v2/steps/connectors    {}            # skip connectors
    POST /v1/onboarding/v2/steps/agent-name    {"agentName": "..."}
    POST /v1/onboarding/v2/steps/agent-avatar  {"agentAvatarUrl": "<preset>"}
    POST /v1/onboarding/v2/steps/memory        {"content": ""}
    POST /v1/onboarding/v2/steps/notification  {"enabled": false}
    POST /v1/onboarding/v2/steps/done          {}
Until this runs, /v1/messages answers 429 {"error":"quota_denied"}.
"""
from __future__ import annotations

import sys
from pathlib import Path

from today_client import TodayAPIError, TodayClient

DEFAULT_AGENT = "Milo"
FALLBACK_AVATAR = "https://assets.today.ai/public-assets/v1/default-avatars/source-fa25f17b42f5-f244ce9d7600.png"


def _post(tc: TodayClient, step: str, body: dict) -> None:
    try:
        tc.api("POST", f"/v1/onboarding/v2/steps/{step}", json_body=body)
        print(f"  {step}: ok")
    except TodayAPIError as exc:
        print(f"  {step}: {exc.status} {str(exc.body)[:120]}")


def activate(tc: TodayClient, *, user_name: str | None = None,
             agent_name: str = DEFAULT_AGENT) -> bool:
    me = tc.me()
    if (me.get("onboarding") or {}).get("finished"):
        print("onboarding already finished")
        return True

    name = user_name or me.get("preferredName") or "Alex"
    print(f"activating account {me.get('id')} ({me.get('account', {}).get('email')})")
    if not me.get("preferredName"):
        _post(tc, "user-name", {"preferredName": name})

    _post(tc, "connectors", {})

    agent = (me.get("defaultAgent") or {}).get("agentName")
    if not agent:
        _post(tc, "agent-name", {"agentName": agent_name})

    avatar = FALLBACK_AVATAR
    try:
        step = tc.api("GET", "/v1/onboarding/v2/steps/agent-avatar")
        options = step.get("avatarOptions") or []
        if options:
            avatar = options[0]
    except TodayAPIError:
        pass
    if not (me.get("defaultAgent") or {}).get("agentAvatarUrl"):
        _post(tc, "agent-avatar", {"agentAvatarUrl": avatar})

    _post(tc, "memory", {"content": ""})
    _post(tc, "notification", {"enabled": False})
    _post(tc, "done", {})

    me = tc.me()
    finished = bool((me.get("onboarding") or {}).get("finished"))
    print("finished:", finished, "| pricing:", me.get("pricingStatus", {}).get("accessPhase"))
    return finished


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: activate.py <cookie_file> [user_name] [agent_name]")
    path = Path(sys.argv[1])
    user = sys.argv[2] if len(sys.argv) > 2 else None
    agent = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_AGENT
    tc = TodayClient(path.read_text().strip())
    sys.exit(0 if activate(tc, user_name=user, agent_name=agent) else 1)
