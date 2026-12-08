"""
In-memory request metrics per pool cookie, persisted to JSON.

Keyed by sha256(cookie) so the dashboard can join metrics with cookie files
without ever storing the cookie itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

PATH = Path(os.environ.get("BRIDGE_METRICS_FILE", "/root/today-bridge/metrics.json"))
_lock = threading.Lock()
_last_save = 0.0
_data: dict = {
    "accounts": {},
    "series": {},
    "totals": {"requests": 0, "served": 0, "errors": 0},
    "started_at": time.time(),
}


def _bucket_increment(field: str) -> None:
    bucket = str(int(time.time() // 60) * 60)
    series = _data.setdefault("series", {})
    row = series.setdefault(bucket, {"served": 0, "errors": 0})
    row[field] = row.get(field, 0) + 1
    if len(series) > 2880:  # keep 48h at 1-minute resolution
        cutoff = int(time.time()) - 48 * 3600
        for k in [k for k in series if int(k) < cutoff]:
            series.pop(k, None)


def key_for(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()


def _load() -> None:
    global _data
    try:
        if PATH.exists():
            loaded = json.loads(PATH.read_text())
            if isinstance(loaded, dict) and "accounts" in loaded:
                _data = loaded
    except Exception:
        pass


def _save(force: bool = False) -> None:
    global _last_save
    now = time.time()
    if not force and now - _last_save < 2:
        return
    _last_save = now
    try:
        PATH.write_text(json.dumps(_data, indent=1))
    except Exception:
        pass


def _entry(key: str) -> dict:
    return _data["accounts"].setdefault(
        key, {"served": 0, "errors": 0, "last_used": None, "last_error": None}
    )


def record_success(cookie: str) -> None:
    with _lock:
        e = _entry(key_for(cookie))
        e["served"] += 1
        e["last_used"] = time.time()
        _data["totals"]["requests"] += 1
        _data["totals"]["served"] += 1
        _bucket_increment("served")
        _save()


def record_error(cookie: str, error: str) -> None:
    with _lock:
        e = _entry(key_for(cookie))
        e["errors"] += 1
        e["last_error"] = error
        e["last_error_at"] = time.time()
        _data["totals"]["requests"] += 1
        _data["totals"]["errors"] += 1
        _bucket_increment("errors")
        _save()


def snapshot() -> dict:
    with _lock:
        return json.loads(json.dumps(_data))


_load()
