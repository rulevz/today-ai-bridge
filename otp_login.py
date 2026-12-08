"""
Email-OTP login for today.ai.

Usage:
    python3 otp_login.py <email> <otp> [out_file]

Calls better-auth /api/auth/sign-in/email-otp, captures the session cookies,
validates them against /api/token + /v1/users/me, and writes the Cookie header
line to out_file (default /root/.today_cookies/account-new.txt).
"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def cookie_pairs(set_cookie_headers: list[str]) -> list[str]:
    pairs = []
    for raw in set_cookie_headers:
        first = raw.split(";", 1)[0].strip()
        if "=" in first and "session_token" in first:
            pairs.append(first)
    return pairs


def next_cookie_path(directory: Path = Path("/root/.today_cookies")) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    used = set()
    for p in directory.glob("account-*.txt"):
        try:
            used.add(int(p.stem.split("-", 1)[1]))
        except (ValueError, IndexError):
            continue
    n = 1
    while n in used:
        n += 1
    return directory / f"account-{n:02d}.txt"


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit("usage: otp_login.py <email> <otp> [out_file]")
    email, otp = sys.argv[1], sys.argv[2]
    out = Path(sys.argv[3]) if len(sys.argv) > 3 else next_cookie_path()

    with httpx.Client(base_url="https://today.ai", timeout=40,
                      headers={"User-Agent": UA, "Origin": "https://today.ai",
                               "Referer": "https://today.ai/login"}) as c:
        r = c.post("/api/auth/sign-in/email-otp", json={"email": email, "otp": otp})
    print("sign-in:", r.status_code, r.text[:300])
    if r.status_code != 200:
        sys.exit(1)

    pairs = cookie_pairs(r.headers.get_list("set-cookie"))
    print("cookies captured:", len(pairs))
    if not pairs:
        sys.exit("no session cookie in response")
    cookie = "; ".join(pairs)

    # validate
    from today_client import TodayClient
    tc = TodayClient(cookie)
    tok = tc.mint_token()
    me = tc.me()
    print("token ok, expires_at_ms =", tok.expires_at_ms)
    print("account:", me.get("account", {}).get("email"),
          "| name:", me.get("preferredName"),
          "| uid:", me.get("id"),
          "| plan:", (me.get("pricingStatus") or {}).get("plan"))

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(cookie + "\n")
    out.chmod(0o600)
    print("written:", out)

    # OTP sign-in can create a brand-new user; finish onboarding so chat works.
    try:
        from activate import activate
        activate(tc)
    except Exception as exc:  # activation is best-effort; cookie is already saved
        print("activation skipped:", repr(exc)[:160])


if __name__ == "__main__":
    main()
