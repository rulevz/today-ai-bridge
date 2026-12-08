"""
Small local dashboard for the today.ai pool.

    http://127.0.0.1:8792

Reads cookie files from TODAY_COOKIE_DIR, probes each account (cached 60s),
and joins with the bridge's own per-account metrics. No secrets leave the box:
the page shows emails/usage, never cookie values.
"""
from __future__ import annotations

import base64
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, Response

from metrics import key_for
from today_client import TodayClient

COOKIE_DIR = Path(os.environ.get("TODAY_COOKIE_DIR", "/root/.today_cookies"))
BRIDGE = os.environ.get("BRIDGE_URL", "http://127.0.0.1:8789")
GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:20128")
REFRESH_SECS = int(os.environ.get("DASH_REFRESH", "60"))

app = FastAPI(title="today.ai pool dashboard")

DASH_USER = os.environ.get("DASH_USER", "").strip()
DASH_PASS = os.environ.get("DASH_PASS", "").strip()

_fail_lock = threading.Lock()
_fails: dict[str, tuple[int, float]] = {}
FAIL_LIMIT = 8
BLOCK_SECS = 600


def _blocked(ip: str) -> bool:
    now = time.time()
    with _fail_lock:
        row = _fails.get(ip)
        if not row:
            return False
        count, until = row
        if until and now < until:
            return True
        if until and now >= until:
            _fails.pop(ip, None)
        return False


def _record_fail(ip: str) -> None:
    now = time.time()
    with _fail_lock:
        count, until = _fails.get(ip, (0, 0.0))
        count += 1
        until = now + BLOCK_SECS if count >= FAIL_LIMIT else until
        _fails[ip] = (count, until)


def _clear_fails(ip: str) -> None:
    with _fail_lock:
        _fails.pop(ip, None)


@app.middleware("http")
async def basic_auth(request, call_next):
    if DASH_USER and DASH_PASS:
        ip = request.client.host if request.client else "?"
        if _blocked(ip):
            return Response(status_code=429, headers={"Retry-After": str(BLOCK_SECS)})
        header = request.headers.get("authorization", "")
        ok = False
        if header.startswith("Basic "):
            try:
                user, _, password = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, DASH_USER) and secrets.compare_digest(password, DASH_PASS)
            except Exception:
                ok = False
        if not ok:
            _record_fail(ip)
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="today-pool"'})
        _clear_fails(ip)
    return await call_next(request)

_state_lock = threading.Lock()
_state: dict = {"accounts": [], "refreshed_at": 0, "refreshing": False}


def _probe(path: Path) -> dict:
    entry = {"file": path.name, "alive": False}
    try:
        cookie = path.read_text().strip()
        entry["key"] = key_for(cookie)
        tc = TodayClient(cookie)
        tc.mint_token()
        me = tc.me()
        entry.update(
            alive=True,
            email=(me.get("account") or {}).get("email"),
            name=me.get("preferredName"),
            uid=me.get("id"),
            plan=(me.get("pricingStatus") or {}).get("plan"),
            onboarding=(me.get("onboarding") or {}).get("finished"),
            access=(me.get("pricingStatus") or {}).get("accessPhase"),
        )
        try:
            pricing = tc.pricing_status() or {}
            usage = ((pricing.get("data") or {}).get("status") or {}).get("usage") or {}
            entry["usage"] = usage.get("remainingPercent")
        except Exception:
            entry["usage"] = None
    except Exception as exc:
        entry["error"] = str(exc)[:160]
    entry["checked_at"] = time.time()
    return entry


def refresh() -> None:
    with _state_lock:
        if _state["refreshing"]:
            return
        _state["refreshing"] = True
    try:
        files = sorted(COOKIE_DIR.glob("*.txt"))
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(_probe, files))
        with _state_lock:
            _state["accounts"] = rows
            _state["refreshed_at"] = time.time()
    finally:
        with _state_lock:
            _state["refreshing"] = False


def _loop() -> None:
    while True:
        try:
            refresh()
        except Exception:
            pass
        time.sleep(REFRESH_SECS)


@app.on_event("startup")
def _start() -> None:
    threading.Thread(target=_loop, daemon=True).start()


@app.get("/api/overview")
def overview() -> dict:
    with _state_lock:
        accounts = [dict(a) for a in _state["accounts"]]
        refreshed = _state["refreshed_at"]
        refreshing = _state["refreshing"]

    bridge_health = None
    metrics = {"accounts": {}, "totals": {}}
    try:
        with httpx.Client(timeout=4) as c:
            bridge_health = c.get(f"{BRIDGE}/health").json()
            metrics = c.get(f"{BRIDGE}/metrics").json()
    except Exception as exc:
        bridge_health = {"status": "down", "error": str(exc)[:120]}

    gateway = None
    try:
        with httpx.Client(timeout=4) as c:
            gateway = c.get(f"{GATEWAY}/api/health").json()
    except Exception as exc:
        gateway = {"ok": False, "error": str(exc)[:120]}

    m_accounts = metrics.get("accounts", {})
    for a in accounts:
        m = m_accounts.get(a.get("key", ""), {})
        a["served"] = m.get("served", 0)
        a["errors"] = m.get("errors", 0)
        a["last_used"] = m.get("last_used")
        a["last_error"] = m.get("last_error")

    series_map = metrics.get("series", {}) or {}
    now_min = int(time.time() // 60) * 60
    series = []
    for i in range(59, -1, -1):
        t = now_min - i * 60
        row = series_map.get(str(t), {})
        series.append({"t": t, "served": row.get("served", 0), "errors": row.get("errors", 0)})

    return {
        "refreshed_at": refreshed,
        "refreshing": refreshing,
        "bridge": bridge_health,
        "gateway": gateway,
        "metrics": metrics.get("totals", {}),
        "series": series,
        "accounts": accounts,
        "pool": {
            "total": len(accounts),
            "alive": sum(1 for a in accounts if a.get("alive")),
        },
    }


@app.post("/api/refresh")
def trigger_refresh() -> dict:
    threading.Thread(target=refresh, daemon=True).start()
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return HTML


HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Today Pool</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0b0e12;--card:#141a21;--line:#222c37;--txt:#e6edf3;--mut:#8b98a5;--ok:#3fb950;--bad:#f85149;--warn:#d29922;--accent:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.45 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:24px}
h1{font-size:20px;margin:0 0 4px;font-weight:650}
.sub{color:var(--mut);font-size:12px;margin-bottom:18px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.card .k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.card .v{font-size:22px;font-weight:650;margin-top:4px}
.card .s{color:var(--mut);font-size:11px;margin-top:2px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid var(--line);font-size:13px}
th{color:var(--mut);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.05em}
tr:last-child td{border-bottom:none}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;background:var(--bad)}
.dot.ok{background:var(--ok)} .dot.warn{background:var(--warn)}
.bar{height:6px;background:#1d2530;border-radius:99px;overflow:hidden;width:90px}
.bar>i{display:block;height:100%;background:var(--ok)}
.usage{display:flex;align-items:center;gap:8px;white-space:nowrap}
.mut{color:var(--mut)}
.btn{background:var(--accent);color:#04101f;border:none;border-radius:8px;padding:8px 12px;font-weight:650;cursor:pointer}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px}
.badge{font-size:11px;padding:2px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mut)}
.badge.ok{color:var(--ok);border-color:#1f4429}
.chartcard{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:18px}
.chartcard .k{margin-bottom:6px}
#chart{width:100%;height:150px;display:block}
.legend{float:right;font-size:11px;color:var(--mut)}
.legend i{display:inline-block;width:8px;height:8px;border-radius:2px;margin:0 4px 0 10px;vertical-align:middle}
@media(max-width:760px){
  .wrap{padding:14px}
  h1{font-size:18px}
  .row{flex-wrap:wrap;align-items:flex-start}
  .cards{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
  .card{padding:12px}
  .card .v{font-size:19px}
  .chartcard{padding:10px}
  #chart{height:120px}
  table{background:transparent;border:none;border-radius:0}
  thead{display:none}
  tbody tr{display:block;background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:10px;padding:6px 4px}
  tbody td{display:flex;justify-content:space-between;align-items:center;gap:12px;border:none;padding:6px 10px;font-size:13px}
  tbody td::before{content:attr(data-label);color:var(--mut);font-size:10px;text-transform:uppercase;letter-spacing:.06em;flex:0 0 auto}
  tbody td[data-label="#"]{color:var(--mut);font-size:11px;padding-bottom:0}
  tbody td[data-label="#"]::before{content:""}
  .usage{gap:6px}
}
</style></head><body><div class="wrap">
<div class="row"><div><h1>Today Pool</h1><div class="sub" id="sub">memuat…</div></div>
<button class="btn" onclick="refresh()">Refresh now</button></div>
<div class="cards">
<div class="card"><div class="k">Accounts</div><div class="v" id="alive">–</div><div class="s" id="total">–</div></div>
<div class="card"><div class="k">Requests served</div><div class="v" id="served">–</div><div class="s" id="errors">–</div></div>
<div class="card"><div class="k">Bridge :8789</div><div class="v" id="bridge">–</div><div class="s" id="bridgeSub">–</div></div>
<div class="card"><div class="k">9router :20128</div><div class="v" id="gw">–</div><div class="s" id="gwSub">–</div></div>
</div>
<div class="chartcard"><div class="k">Requests per minute · 60m <span class="legend"><i style="background:#3fb950"></i>served <i style="background:#f85149"></i>errors</span></div><canvas id="chart"></canvas></div>
<table><thead><tr><th>#</th><th>Akun</th><th>Plan</th><th>Usage</th><th>Served</th><th>Err</th><th>Last used</th><th>Status</th></tr></thead>
<tbody id="rows"><tr><td colspan="8" class="mut">loading…</td></tr></tbody></table>
</div><script>
const fmt=t=>t?new Date(t*1000).toLocaleTimeString():'–';
const ago=t=>{if(!t)return'–';const s=Math.max(0,(Date.now()/1000-t));const m=s/60;if(m<1)return Math.floor(s)+'s';if(m<60)return Math.floor(m)+'m';return Math.floor(m/60)+'h'};
function drawChart(series){
  const c=document.getElementById('chart'); if(!c) return;
  const dpr=window.devicePixelRatio||1, w=c.clientWidth||900, h=c.clientHeight||150;
  c.width=w*dpr; c.height=h*dpr;
  const ctx=c.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
  const top=10, bottom=18, max=Math.max(1,...series.map(s=>s.served+s.errors));
  const n=series.length, bw=w/n;
  ctx.strokeStyle='#222c37'; ctx.beginPath(); ctx.moveTo(0,h-bottom); ctx.lineTo(w,h-bottom); ctx.stroke();
  ctx.fillStyle='#8b98a5'; ctx.font='10px ui-sans-serif,system-ui';
  ctx.fillText(String(max),2,top+2);
  series.forEach((s,i)=>{
    const x=i*bw, plot=h-bottom-top;
    let sh=(s.served/max)*plot, eh=(s.errors/max)*plot;
    if(s.served){ctx.fillStyle='#3fb950';ctx.fillRect(x+1,h-bottom-sh,Math.max(1,bw-2),sh);}
    if(s.errors){ctx.fillStyle='#f85149';ctx.fillRect(x+1,h-bottom-sh-eh,Math.max(1,bw-2),eh);}
  });
  for(let i=0;i<n;i+=15){
    const t=new Date(series[i].t*1000);
    const hh=String(t.getHours()).padStart(2,'0')+':'+String(t.getMinutes()).padStart(2,'0');
    ctx.fillStyle='#8b98a5'; ctx.fillText(hh,i*bw+2,h-5);
  }
}
window.addEventListener('resize',()=>{if(window._series)drawChart(window._series)});
async function load(){
  try{const r=await fetch('/api/overview');const d=await r.json();
    document.getElementById('alive').textContent=d.pool.alive;
    document.getElementById('total').textContent='total '+d.pool.total;
    document.getElementById('served').textContent=d.metrics.served??0;
    document.getElementById('errors').textContent=(d.metrics.errors??0)+' errors';
    const b=d.bridge||{};document.getElementById('bridge').textContent=b.status==='ok'?'OK':'DOWN';
    document.getElementById('bridgeSub').textContent=b.cookies_total!=null?`${b.cookies_alive}/${b.cookies_total} cookies`:'';
    const g=d.gateway||{};document.getElementById('gw').textContent=g.ok?'OK':'DOWN';
    document.getElementById('gwSub').textContent=g.ok?'health ok':'unreachable';
    document.getElementById('sub').textContent='diperbarui '+fmt(d.refreshed_at)+(d.refreshing?' · refreshing…':'');
    window._series=d.series||[]; drawChart(window._series);
    const rows=d.accounts.map((a,i)=>{const ok=a.alive;const usage=a.usage==null?'–':a.usage+'%';
      return `<tr><td class="mut" data-label="#">${i+1}</td><td data-label="Akun"><span><b>${a.email||a.file}</b><div class="mut">${a.name||''}</div></span></td>
      <td data-label="Plan">${a.plan||'–'}</td><td data-label="Usage"><div class="usage"><div class="bar"><i style="width:${a.usage||0}%"></i></div><span class="mut">${usage}</span></div></td>
      <td data-label="Served">${a.served??0}</td><td data-label="Err">${a.errors??0}</td><td data-label="Last used">${ago(a.last_used)}</td>
      <td data-label="Status"><span><span class="dot ${ok?'ok':''}"></span>${ok?'alive':'dead'}</span></td></tr>`}).join('');
    document.getElementById('rows').innerHTML=rows||'<tr><td colspan="8" class="mut">no cookies</td></tr>';
  }catch(e){document.getElementById('sub').textContent='error: '+e}
}
async function refresh(){await fetch('/api/refresh',{method:'POST'});setTimeout(load,800)}
load();setInterval(load,15000);
</script></body></html>
"""
