"""Cap how many expensive requests run at once, per client and in total.

WHY A SECOND LIMITER. `ratelimit.py` counts requests per minute, and the site still went down on
2026-12-28: one client sent about 30 requests a minute -- a twentieth of the anonymous allowance,
and core staff have no per-minute limit at all -- but each took seconds and hundreds of MB. The
app is ONE uvicorn process on ONE shared vCPU, so a handful of those in flight pinned the CPU at
100% for a quarter of an hour and took the sibling app on the same plan down with it. The count
was never the problem; the number running at the same moment was.

WHAT IT DOES. Requests to /api/* and tool calls (POST) to the MCP mounts take a slot before they
run and give it back when the response is finished. A client with its slots full WAITS -- so a
page that fires fifteen calls at once still loads, a few at a time -- and gets 429 only if no slot
frees within the wait. A total cap does the same across all clients and answers 503. A script that
loops is slowed to what the server can serve instead of being allowed to bury it.

It is a pure ASGI layer: it never reads or buffers a body, so streamed responses keep streaming,
and it covers the mounted MCP apps, which the http middleware in main.py does not see.

    FRAN_API_CONCURRENCY_KEY    in flight per access key (X-FRAN-Key), scripts and agents   default 2
    FRAN_API_CONCURRENCY        in flight per address with no key, a browser or a classroom  default 8
    FRAN_API_CONCURRENCY_TOTAL  in flight across everyone                                    default 12
    FRAN_API_CONCURRENCY_HEAVY        in flight per client on the heavy routes below             default 1
    FRAN_API_CONCURRENCY_HEAVY_TOTAL  in flight across everyone on the heavy routes              default 2
    FRAN_API_QUEUE_WAIT         seconds a request may wait for a slot                        default 20
    FRAN_SLOW_REQUEST_S         log a guarded request that takes longer than this            default 5
A limit of 0 turns that cap off.

DAILY ALLOWANCE. The caps above stop a burst. They do not stop a patient client that asks politely
all day and walks the corpus. So each client also has an allowance over a rolling 24 hours, counted
in response bytes (the measure of how much data left) and in requests. For scale: in the month
before this was written the WHOLE site sent a median of 3.5 MB and at most 22 MB a day, in at most
3,500 requests. A client over its allowance gets 429 with Retry-After until enough has aged out.

    tier                      bytes / 24 h                      requests / 24 h
    no key (per address)      FRAN_API_DAILY_MB           25    FRAN_API_DAILY_REQUESTS           5000
    approved key              FRAN_API_DAILY_MB_KEY      250    FRAN_API_DAILY_REQUESTS_KEY      20000
    staff key                 FRAN_API_DAILY_MB_STAFF   1000    FRAN_API_DAILY_REQUESTS_STAFF    50000

A key counts only if it is a real one (mcp_keys.resolve_key); a made-up X-FRAN-Key is treated as
no key, so inventing keys does not mint fresh allowances. The counts live in this process: a
restart or deploy clears them, and a client spread over many addresses is not one client here.
Those two need the platform's edge, not this file.

The no-key allowance is just above the whole site's busiest day. A class of 30 behind one campus
address can reach it: raise FRAN_API_DAILY_MB for the day, or give the class a key.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time

from . import ratelimit

EXEMPT = {"/api/health", "/api/counts", "/api/me"}     # polled by every open tab; cheap
MCP_PREFIXES = ("/mcp-auth", "/mcp")
# Routes that pull a whole run's precursors into this process and compare them in Python. These
# are what was called 6-8 at a time, keyless, for 500 runs on 2026-12-28. The page that uses them
# opens one run at a time, so one in flight per client costs a person nothing.
HEAVY_PREFIXES = ("/api/engines/run/",)


def _env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class _Slots:
    """A counting gate whose waiters are served in arrival order."""

    def __init__(self, limit: int):
        self.limit, self.busy, self.waiters = limit, 0, 0
        self._cond = asyncio.Condition()

    async def take(self, wait_s: float) -> bool:
        async with self._cond:
            self.waiters += 1
            try:
                await asyncio.wait_for(self._cond.wait_for(lambda: self.busy < self.limit), wait_s)
            except asyncio.TimeoutError:
                return False
            finally:
                self.waiters -= 1
            self.busy += 1
            return True

    async def give(self) -> None:
        async with self._cond:
            self.busy -= 1
            self._cond.notify()

    @property
    def idle(self) -> bool:
        return self.busy == 0 and self.waiters == 0


class LoadGuard:
    def __init__(self, app):
        self.app = app
        self.per_key = int(_env("FRAN_API_CONCURRENCY_KEY", 2))
        self.per_ip = int(_env("FRAN_API_CONCURRENCY", 8))
        self.total = int(_env("FRAN_API_CONCURRENCY_TOTAL", 12))
        self.heavy = int(_env("FRAN_API_CONCURRENCY_HEAVY", 1))
        self.heavy_total = int(_env("FRAN_API_CONCURRENCY_HEAVY_TOTAL", 2))
        self._heavy_all: _Slots | None = None
        mb = 1024 * 1024
        # tier -> (in flight, bytes per 24 h, requests per 24 h)
        self.tiers = {
            "ip": (self.per_ip, _env("FRAN_API_DAILY_MB", 25) * mb, _env("FRAN_API_DAILY_REQUESTS", 5000)),
            "key": (self.per_key, _env("FRAN_API_DAILY_MB_KEY", 250) * mb,
                    _env("FRAN_API_DAILY_REQUESTS_KEY", 20000)),
            "staff": (self.per_key, _env("FRAN_API_DAILY_MB_STAFF", 1000) * mb,
                      _env("FRAN_API_DAILY_REQUESTS_STAFF", 50000)),
        }
        self._spent: dict[str, dict[int, list]] = {}      # client -> hour -> [bytes, requests]
        self._last_gc = 0
        self.wait_s = _env("FRAN_API_QUEUE_WAIT", 20)
        self.slow_s = _env("FRAN_SLOW_REQUEST_S", 5)
        self._clients: dict[str, _Slots] = {}
        self._all: _Slots | None = None

    @staticmethod
    def guarded(scope) -> bool:
        path = scope.get("path", "")
        if path.startswith("/api/"):
            return path not in EXEMPT
        # MCP: a tool call is a POST. The GET is a long-lived event stream and would hold a slot
        # for as long as the client stays connected.
        return scope.get("method") == "POST" and any(
            path == p or path.startswith(p + "/") for p in MCP_PREFIXES)

    def _client(self, scope) -> tuple[str, str]:
        """(client id, tier). Tier is "staff" or "key" only for a key that resolves."""
        headers = {}
        for k, v in scope.get("headers") or []:
            headers.setdefault(k.decode("latin-1").lower(), []).append(v.decode("latin-1"))
        key = (headers.get("x-fran-key") or [""])[0].strip()
        if key:
            try:
                from . import mcp_keys
                who = mcp_keys.resolve_key(key)
            except Exception:                                            # noqa: BLE001
                who = None
            if who:
                tier = "staff" if who[1] == "staff" else "key"
                return f"{tier}:" + hashlib.sha256(who[0].encode()).hexdigest()[:12], tier
        hops = [h.strip() for h in ",".join(headers.get("x-forwarded-for", [])).split(",") if h.strip()]
        ip = ratelimit._strip_port(hops[-1]) if hops else ((scope.get("client") or ("?",))[0])
        return f"ip:{ip}", "ip"

    # -- daily allowance ------------------------------------------------------------------------
    def _used(self, who: str, hour: int) -> tuple[float, float]:
        mine = self._spent.get(who) or {}
        for h in [h for h in mine if h <= hour - 24]:
            del mine[h]
        return sum(v[0] for v in mine.values()), sum(v[1] for v in mine.values())

    def _retry_after(self, who: str, hour: int, now: float) -> int:
        oldest = min(self._spent.get(who) or {hour: 0})
        return max(60, int((oldest + 24 + 1) * 3600 - now))

    def _spend(self, who: str, hour: int, nbytes: int, nreq: int) -> None:
        cell = self._spent.setdefault(who, {}).setdefault(hour, [0, 0])
        cell[0] += nbytes
        cell[1] += nreq
        if hour != self._last_gc:                         # once an hour, drop clients gone 24 h
            self._last_gc = hour
            for k in [k for k, v in self._spent.items() if max(v) <= hour - 24]:
                del self._spent[k]

    @staticmethod
    async def _refuse(send, status: int, detail: str, retry_after: int = 5) -> None:
        body = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"retry-after", str(retry_after).encode()),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    def _slots(self, name: str, limit: int) -> _Slots | None:
        if limit <= 0:
            return None
        got = self._clients.get(name)
        if got is None:
            got = self._clients[name] = _Slots(limit)
        return got

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.guarded(scope):
            await self.app(scope, receive, send)
            return
        who, tier = self._client(scope)
        limit, day_bytes, day_reqs = self.tiers[tier]
        now = time.time()
        hour = int(now // 3600)
        used_bytes, used_reqs = self._used(who, hour)
        if (day_bytes > 0 and used_bytes >= day_bytes) or (day_reqs > 0 and used_reqs >= day_reqs):
            print(f"daily-allowance-refused client={tier}:{hashlib.sha256(who.encode()).hexdigest()[:8]} "
                  f"bytes={int(used_bytes)} requests={int(used_reqs)} path={scope.get('path')}", flush=True)
            await self._refuse(send, 429, (
                "This client has used its FRAN allowance for the last 24 hours. The site is for "
                "looking things up, not for copying the corpus; for bulk data ask the UC Davis "
                "Proteomics Core."), self._retry_after(who, hour, now))
            return
        self._spend(who, hour, 0, 1)
        busy_client = ("Too many requests in progress from this client. Send them one at a time; "
                       "for bulk work ask the UC Davis Proteomics Core about direct access.")
        busy_site = "FRAN is busy. Try again in a few seconds."
        if self.total > 0 and self._all is None:
            self._all = _Slots(self.total)
        if self.heavy_total > 0 and self._heavy_all is None:
            self._heavy_all = _Slots(self.heavy_total)
        # Narrowest gate first, so a client queued behind its own requests holds nothing shared.
        gates: list[tuple[str | None, _Slots, int, str]] = []
        if scope.get("path", "").startswith(HEAVY_PREFIXES):
            h = self._slots(who + "|heavy", self.heavy)
            if h is not None:
                gates.append((who + "|heavy", h, 429, busy_client))
        m = self._slots(who, limit)
        if m is not None:
            gates.append((who, m, 429, busy_client))
        if gates and gates[0][0].endswith("|heavy") and self._heavy_all is not None:
            gates.append((None, self._heavy_all, 503, busy_site))
        if self._all is not None:
            gates.append((None, self._all, 503, busy_site))

        t0 = time.monotonic()
        held: list[_Slots] = []
        status, sent, waited, ran = [0], [0], 0.0, False
        try:
            for _name, slots, code, detail in gates:
                if not await slots.take(self.wait_s):
                    await self._refuse(send, code, detail)
                    return
                held.append(slots)
            waited = time.monotonic() - t0
            ran = True

            async def _send(message):
                if message["type"] == "http.response.start":
                    status[0] = message["status"]
                elif message["type"] == "http.response.body":
                    sent[0] += len(message.get("body") or b"")
                await send(message)

            await self.app(scope, receive, _send)
        finally:
            for slots in reversed(held):
                await slots.give()
            for name, slots, _c, _d in gates:
                if name and slots.idle and self._clients.get(name) is slots:
                    del self._clients[name]
            if sent[0]:
                self._spend(who, int(time.time() // 3600), sent[0], 0)
            took = time.monotonic() - t0
            if ran and self.slow_s > 0 and took > self.slow_s:
                # Path only: a query string can carry what someone searched for.
                print(f"slow-request {scope.get('method')} {scope.get('path')} status={status[0]} "
                      f"took={took:.1f}s waited={waited:.1f}s client={who.split(':')[0]}"
                      f":{hashlib.sha256(who.encode()).hexdigest()[:8]}", flush=True)
