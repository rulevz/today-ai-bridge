"""
Session probe: verifies TODAY_COOKIE against today.ai and dumps account state.
Usage: python3 probe.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from today_client import TodayAPIError, TodayAuthError, TodayClient


def load_cookie() -> str:
    cookie = os.environ.get("TODAY_COOKIE", "").strip()
    if not cookie and os.environ.get("TODAY_COOKIE_FILE"):
        p = Path(os.path.expanduser(os.environ["TODAY_COOKIE_FILE"]))
        if p.exists():
            cookie = p.read_text().strip()
    if not cookie:
        sys.exit("TODAY_COOKIE / TODAY_COOKIE_FILE not set")
    return cookie


def main() -> None:
    tc = TodayClient(load_cookie())
    tok = tc.mint_token()
    print(f"token: {tok.value[:18]}...  expires_at_ms={tok.expires_at_ms}")
    for label, fn in (
        ("me", tc.me),
        ("capabilities", tc.capabilities),
        ("pricing", tc.pricing_status),
    ):
        try:
            data = fn()
            print(f"\n== {label} ==\n{json.dumps(data, indent=2, ensure_ascii=False)[:4000]}")
        except TodayAuthError as exc:
            print(f"\n== {label} == AUTH ERROR: {exc}")
        except TodayAPIError as exc:
            print(f"\n== {label} == API ERROR: {exc}")
    try:
        conv = tc.api("GET", "/v1/config")
        print(f"\n== config ==\n{json.dumps(conv, indent=2, ensure_ascii=False)[:4000]}")
    except TodayAPIError as exc:
        print(f"\n== config == API ERROR: {exc}")


if __name__ == "__main__":
    main()
