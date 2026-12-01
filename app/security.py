"""API-key auth, roles and per-firm rate limiting.

The firm is derived from the API key only. No endpoint accepts a firm id from
the caller, so there is no parameter an attacker could change to cross tenants.
"""
import hashlib
import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Request

from .db import connect


@dataclass(frozen=True)
class Principal:
    key_id: str
    firm_id: str
    role: str  # read | write | support


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def get_conn(request: Request):
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


class RateLimiter:
    """Sliding window per firm. In-process only: see NOTES.md for the 100x caveat."""

    def __init__(self):
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, firm_id: str, limit: int, window: float = 60.0):
        now = time.monotonic()
        with self.lock:
            q = self.hits[firm_id]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                retry = max(1, int(window - (now - q[0])) + 1)
                raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(retry)})
            q.append(now)


def authenticate(request: Request, x_api_key: str | None = Header(None), conn=Depends(get_conn)) -> Principal:
    if not x_api_key:
        raise HTTPException(401, "missing X-API-Key")
    row = conn.execute(
        "SELECT id, firm_id, role FROM api_keys WHERE key_hash=? AND revoked=0", (hash_key(x_api_key),)
    ).fetchone()
    if not row:
        raise HTTPException(401, "invalid API key")
    limit = int(os.environ.get("LEDGER_RATE_LIMIT_PER_MIN", "1200"))
    request.app.state.limiter.check(row["firm_id"], limit)
    return Principal(row["id"], row["firm_id"], row["role"])


def require(*roles: str):
    def dep(p: Principal = Depends(authenticate)) -> Principal:
        if p.role not in roles:
            raise HTTPException(403, f"role '{p.role}' cannot perform this action")
        return p

    return dep


# 'write' keys can also read; 'support' is deliberately isolated to the support view.
can_read = require("read", "write")
can_write = require("write")
is_support = require("support")
