# today.ai bridge

OpenAI-compatible local API (`/v1/chat/completions`, `/v1/models`) in front of
https://today.ai — the "Knows you, acts before you ask" personal assistant.

## What it actually talks to

Recon of build `74230c6e64044dfb946982a6c96db075` (2026-12-05):

- Web app: Next.js on Cloudflare (`x-opennext: 1`), better-auth at `/api/auth/*`
- Auth: Google / Microsoft OAuth only. Email+password signup is disabled
  (`EMAIL_PASSWORD_SIGN_UP_DISABLED`, verified via `/api/auth/sign-up/email`).
- Session cookie (host `today.ai`) → `POST /api/token` with
  `{"audience":"https://api.today.ai","expiresIn":3600}` → JWT (1 h).
- API gateway: `https://api.today.ai` (Bearer JWT). `/health` is public;
  everything under `/v1/*` needs the JWT.
- Chat protocol "canonical-v1" (all verified live):
  - `POST /v1/messages`
    ```json
    {
      "clientMessageId": "<uuid>",
      "isMainChat": true,
      "body": {"parts": [{"id": "<uuid>", "type": "text", "text": "..."}]}
    }
    ```
    → 202 receipt; `receipt.canonicalMessage.cursor` is the turn cursor.
  - `GET /v1/conversations/messages?isMainChat=true&after=<cursor>&limit=N`
    returns items created after the cursor. `afterSequence`/`waitMs` are rejected
    with 400 on this endpoint — the web client polls it, there is no long-poll.
  - `GET /v1/conversations/presentation?isMainChat=true` gives typing/working
    state only (`text: []`), no token text.
  - Messages carry `body.parts[]` as `{messageType:"text", content:{text}}`.
    The assistant answer lands as one completed snapshot (`isFinal: true`), so
    the bridge emits it as 1-3 SSE deltas (not real token streaming).
- Plans: Free / Pro / Ultra, billing via Stripe / App Store / Google Play.
  Free includes "Daily conversations"; complex tasks (Deep Research, Browser
  Actions) draw from a weekly usage allowance.
- The web UI also calls the same API through `https://today.ai/api/cloud/v1/*`
  (same-origin proxy); that proxy needs the bearer token too.

The bridge diffs message snapshots into OpenAI SSE deltas.

## Setup

```bash
cd /root/today-bridge
pip install -r requirements.txt

# 1) Log in at https://today.ai in your browser (Google/Microsoft).
# 2) DevTools -> Network -> any today.ai request -> Request Headers -> Cookie
#    Copy the whole Cookie value. It contains better-auth.session_token=...
# 3) Either a single cookie:
export TODAY_COOKIE='better-auth.session_token=...; ...'
#    or a directory of per-account cookies (recommended, see rotation below):
export TODAY_COOKIE_DIR=/root/.today_cookies

# 4) Sanity check the session + see account state
python3 probe.py

# 5) Run
python3 server.py     # 127.0.0.1:8789
```

Health/models:

```bash
curl -s http://127.0.0.1:8789/v1/models
curl -s http://127.0.0.1:8789/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"today","messages":[{"role":"user","content":"halo"}]}'
```

SSE streaming:

```bash
curl -N http://127.0.0.1:8789/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"today","stream":true,"messages":[{"role":"user","content":"halo"}]}'
```

## Env

| var | meaning |
|---|---|
| `TODAY_COOKIE_DIR` | directory of `*.txt` cookie files, one per account (rotation) |
| `TODAY_COOKIE` / `TODAY_COOKIE_FILE` | single cookie fallback |
| `TODAY_MODEL_NAME` | model id exposed by the bridge (default `today`) |
| `BRIDGE_API_KEY` | optional client-side key; when set, clients send `Authorization: Bearer <key>` |
| `BRIDGE_HOST` / `BRIDGE_PORT` | bind (default 127.0.0.1:8789) |
| `TODAY_DEBUG=1` | dump raw upstream payloads |
| `TODAY_DEVICE_ID` | stable device id header |
| `TZ_NAME` | value for `X-Timezone` (default Asia/Jakarta) |

## Multiple accounts (rotation)

Put one cookie per account in a directory:

```bash
mkdir -p /root/.today_cookies && chmod 700 /root/.today_cookies
printf '%s\n' "$COOKIE_A" > /root/.today_cookies/account-01.txt
printf '%s\n' "$COOKIE_B" > /root/.today_cookies/account-02.txt
chmod 600 /root/.today_cookies/*.txt
export TODAY_COOKIE_DIR=/root/.today_cookies
```

`pool.py` keeps one `TodayClient` (and JWT cache) per cookie and rotates
round-robin per request. A cookie answering 401 is marked dead for the process
lifetime and the request fails over to the next one before any text is emitted.
`GET /health` reports `cookies_total` / `cookies_alive`.

Regenerate a per-account report (email, uid, plan, usage, dead entries):

```bash
TODAY_COOKIE_DIR=/root/.today_cookies python3 pool_report.py status.json
```

## Email OTP login (no browser)

today.ai accepts email OTP for existing accounts even though the login page only
shows Google/Microsoft:

```bash
curl -X POST https://today.ai/api/auth/email-otp/send-verification-otp \
  -H 'Content-Type: application/json' -H 'Origin: https://today.ai' \
  -d '{"email":"you@example.com","type":"sign-in"}'

python3 otp_login.py you@example.com <OTP> /root/.today_cookies/account-03.txt
```

`otp_login.py` performs `/api/auth/sign-in/email-otp`, captures the
`__Secure-better-auth.session_token` cookies, validates them against
`/api/token` + `/v1/users/me`, and writes a 0600 cookie file ready for the pool.

### Fresh accounts need activation

OTP sign-in with an email that has no account creates the user, but onboarding
stays unfinished and every send answers `429 {"error":"quota_denied"}`.
`activate.py` completes the v2 onboarding over the API:

```
user-name -> connectors (skip) -> agent-name -> agent-avatar -> memory -> notification -> done
```

`otp_login.py` calls it automatically after saving the cookie; manual run:

```bash
python3 activate.py /root/.today_cookies/account-10.txt Alex Milo
```

After `done`, `accessPhase` becomes `normal` and chat works. `pool.py` also
skips a 429/402/403 account for 30 minutes instead of failing the request.

## Wire into Hermes

```yaml
custom_providers:
  - name: Today
    base_url: http://127.0.0.1:8789/v1
    key_env: BRIDGE_API_KEY      # or any dummy when BRIDGE_API_KEY is unset
    api_mode: chat_completions
    model: today
    models: {today: {}}
```

## Run as a service

```bash
sudo cp deploy/today-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now today-bridge
```

## Dashboard

Small monitor (systemd unit `deploy/today-dashboard.service`) bound to
`0.0.0.0:8792`, reachable at `http://172.237.69.7:8792` (public VPS IP; change
`--host` in the unit to restrict). It probes every cookie in `TODAY_COOKIE_DIR`
(cached 60 s) and joins the result with per-account request metrics from the
bridge's `GET /metrics`:

- cards: alive/total, requests served, bridge health, 9router health
- chart: served/errors per minute over the last 60 minutes (`metrics.series`)
- table: email, plan, usage bar, served/errors, last used, alive/dead
- `POST /api/refresh` re-probes immediately; the page auto-refreshes every 15 s

HTTP Basic auth is on when `DASH_USER` / `DASH_PASS` are set (unit reads
`/root/.today_dashboard.env`, mode 0600). The dashboard never stores or shows
cookie values; metrics are keyed by `sha256(cookie)`.

The public bind speaks plain HTTP, so Basic auth credentials travel base64
(not encrypted): keep the URL/credentials private and put a TLS reverse proxy
in front if you need real protection.

## Model selection

today.ai exposes routing modes plus explicit models. The bridge maps them to
model ids and sends the matching `mode` field on `POST /v1/messages`:

| model id | upstream mode | notes |
|---|---|---|
| `today` | `model.deepseek-v4.1-flash` | **default** (`TODAY_DEFAULT_MODE`) |
| `today-deepseek` | `model.deepseek-v4.1-flash` | explicit |
| `today-glm` | `model.glm-5.3` | plan-gated |
| `today-fast` | `mode.fast` | free plan |
| `today-balanced` | `mode.balanced` | free plan |
| `today-power` | `mode.power` | Pro/Ultra only |

Through 9router they appear as `today/today`, `today/today-deepseek`,
`today/today-glm`, `today/today-fast`, `today/today-balanced`,
`today/today-power` (refresh the provider test to pull the catalog).

Caveat: the API accepts the `mode` field and answers normally, but the response
carries no model metadata, so routing is not independently verifiable from the
client. Setting the account default via `PUT /v1/pricing/model-option` with
`model.deepseek-v4.1-flash` answers `403 auth.forbidden` on a free plan.

**Forced default:** `TODAY_FORCE_MODE` (default `model.deepseek-v4.1-flash`)
overrides the mode for *every* model id, so even `today-glm`/`today-power`
requests go out as DeepSeek V4.1 Flash. Set `TODAY_FORCE_MODE=` (empty) to
restore the per-id mapping above via `TODAY_DEFAULT_MODE` + suffixes.

## Use from 9router

The bridge is a plain OpenAI-compatible node, so 9router can consume it directly:

1. `POST /api/provider-nodes` with
   `{"name":"Today AI","prefix":"today","apiType":"chat","baseUrl":"http://127.0.0.1:8789/v1","type":"openai-compatible"}`
2. `POST /api/providers` with `{"provider":"<node id>","apiKey":"sk-today-bridge","name":"Today AI"}`
3. Call the gateway with model `today/today`.

The bridge ignores the API key (set `BRIDGE_API_KEY` if you want to require one).

## Test without an account

`bash test_e2e.sh` boots a mock of the same protocol on :9788 and exercises
models, non-stream and stream paths end to end.

## Reality check

- Verified live on 2026-12-08 against a real free-plan account: non-stream and
  stream both return real replies; the upstream answers in ~2-7 s.
- today.ai sees every prompt and completion in cleartext; this is your personal
  assistant thread, so keep public/own data only if you care about that.
- The account plan governs usage. `free_chat_limited` is a real gate.
- Session cookie = full account access. Keep it 0600, local only.
