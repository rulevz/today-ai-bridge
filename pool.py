"""
Cookie pool for the today.ai bridge.

Loads every `*.txt` cookie from a directory (or a single cookie), keeps one
TodayClient per cookie so JWT caches are reused, and rotates round-robin.
A client whose session answers 401 is marked dead and skipped.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from pathlib import Path

from today_client import TodayAuthError, TodayClient

log = logging.getLogger("today.pool")


class ClientPool:
    def __init__(self, cookie_dir: str | None = None, cookie: str | None = None,
                 cookie_file: str | None = None):
        self.cookie_dir = Path(os.path.expanduser(cookie_dir)) if cookie_dir else None
        self.static_cookie = cookie
        self.cookie_file = Path(os.path.expanduser(cookie_file)) if cookie_file else None
        self._lock = threading.Lock()
        self._clients: dict[str, TodayClient] = {}
        self._dead: set[str] = set()
        self._limited: dict[str, float] = {}
        self._index = 0
        self._signature: tuple = ()

    # ------------------------------------------------------------------
    def _load_sources(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self.cookie_dir and self.cookie_dir.is_dir():
            for path in sorted(self.cookie_dir.glob("*.txt")):
                try:
                    raw = path.read_text().strip()
                except OSError:
                    continue
                if raw:
                    out.append((str(path), raw))
        if not out and self.static_cookie:
            out.append(("<env>", self.static_cookie.strip()))
        if not out and self.cookie_file and self.cookie_file.is_file():
            raw = self.cookie_file.read_text().strip()
            if raw:
                out.append((str(self.cookie_file), raw))
        return out

    def _refresh(self) -> None:
        sources = self._load_sources()
        signature = tuple(sorted(hashlib.sha256(c.encode()).hexdigest() for _, c in sources))
        if signature == self._signature:
            return
        with self._lock:
            self._signature = signature
            keep = {}
            for origin, cookie in sources:
                key = hashlib.sha256(cookie.encode()).hexdigest()
                client = self._clients.get(key)
                if client is None:
                    client = TodayClient(cookie)
                    log.info("pool: loaded cookie %s (%s)", origin, key[:8])
                keep[key] = client
            self._clients = keep
            self._dead &= set(keep)
            self._index = 0

    # ------------------------------------------------------------------
    def size(self) -> int:
        self._refresh()
        return len(self._clients)

    def alive(self) -> int:
        self._refresh()
        return len([k for k in self._clients if k not in self._dead])

    def mark_dead(self, client: TodayClient) -> None:
        key = hashlib.sha256(client.cookie.encode()).hexdigest()
        if key in self._clients:
            self._dead.add(key)
            log.warning("pool: cookie %s marked dead", key[:8])

    def mark_limited(self, client: TodayClient, seconds: float = 1800) -> None:
        """Quota/plan refusal: skip this account for a while, not forever."""
        key = hashlib.sha256(client.cookie.encode()).hexdigest()
        if key in self._clients:
            self._limited[key] = time.time() + seconds
            log.warning("pool: cookie %s limited for %.0fs", key[:8], seconds)

    def _usable(self, key: str) -> bool:
        until = self._limited.get(key)
        if until is None:
            return True
        if time.time() >= until:
            self._limited.pop(key, None)
            return True
        return False

    def candidates(self, exclude: set[str] | None = None) -> list[TodayClient]:
        """Clients to try for one request, starting at the rotation index."""
        self._refresh()
        exclude = exclude or set()
        with self._lock:
            keys = [k for k in self._clients
                    if k not in self._dead and k not in exclude and self._usable(k)]
            if not keys:
                return []
            start = self._index % len(keys)
            ordered = keys[start:] + keys[:start]
            self._index = (self._index + 1) % max(1, len(keys))
        return [self._clients[k] for k in ordered]


_pool_lock = threading.Lock()
_pool: ClientPool | None = None


def get_pool() -> ClientPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ClientPool(
                cookie_dir=os.environ.get("TODAY_COOKIE_DIR"),
                cookie=os.environ.get("TODAY_COOKIE") or None,
                cookie_file=os.environ.get("TODAY_COOKIE_FILE") or None,
            )
        return _pool
