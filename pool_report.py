"""
Regenerate the pool status report from the live cookies.

Usage:
    python3 pool_report.py [/root/today-bridge-secrets/status.json]

Reads every *.txt in TODAY_COOKIE_DIR (default /root/.today_cookies), mints a
JWT per account, calls /v1/users/me, and writes a JSON report with valid/dead
entries. Dead entries keep the error so a later run can show what changed.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from today_client import TodayAuthError, TodayClient

COOKIE_DIR = Path(os.environ.get("TODAY_COOKIE_DIR", "/root/.today_cookies"))


def probe(path: Path) -> dict:
    cookie = path.read_text().strip()
    entry = {"file": path.name}
    try:
        tc = TodayClient(cookie)
        tc.mint_token()
        me = tc.me()
        pricing = {}
        try:
            pricing = tc.pricing_status() or {}
        except Exception:
            pass
        usage = ((pricing.get("data") or {}).get("status") or {}).get("usage") or {}
        entry.update(
            ok=True,
            email=(me.get("account") or {}).get("email"),
            name=me.get("preferredName"),
            uid=me.get("id"),
            plan=(me.get("pricingStatus") or {}).get("plan"),
            usage_left_pct=usage.get("remainingPercent"),
        )
    except TodayAuthError as exc:
        entry.update(ok=False, error=str(exc)[:160])
    except Exception as exc:  # network/API errors count as unknown, not dead
        entry.update(ok=None, error=repr(exc)[:160])
    return entry


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "status.json")
    files = sorted(COOKIE_DIR.glob("*.txt"))
    entries = [probe(p) for p in files]
    report = {
        "validated_at": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()),
        "valid": [e for e in entries if e.get("ok") is True],
        "dead": [e for e in entries if e.get("ok") is False],
        "unknown": [e for e in entries if e.get("ok") is None],
    }
    out.write_text(json.dumps(report, indent=1) + "\n")
    print(f"valid={len(report['valid'])} dead={len(report['dead'])} unknown={len(report['unknown'])}")
    for e in report["valid"]:
        print(f"  {e['file']:18} {e.get('email')}  {e.get('plan')}  usage={e.get('usage_left_pct')}")
    for e in report["dead"]:
        print(f"  DEAD {e['file']}: {e.get('error')}")
    print("written:", out)


if __name__ == "__main__":
    main()
