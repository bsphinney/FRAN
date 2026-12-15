"""Minimal in-process rate limiter (per key, sliding window). Not distributed — it is per-worker
and approximate, which is all the public fragment/spectrum endpoints need: it blocks a single client
from scraping the blob-backed spectra in a tight loop. Strong global limits would live at the edge
(Azure Front Door / API Management), not here.
"""
from __future__ import annotations

import re
import threading
import time
from collections import defaultdict, deque

_PORT_SUFFIX = re.compile(r":\d+$")


def client_ip(request) -> str:
    """Stable per-client key from behind Azure App Service. Azure sets X-Forwarded-For's first hop
    to `client_ip:port`, and the port changes every request — strip it, or the limiter keys on a
    value that's unique per request and never trips."""
    xff = (request.headers.get("x-forwarded-for", "") or "").split(",")[0].strip()
    if xff:
        return _PORT_SUFFIX.sub("", xff)  # "1.2.3.4:5678" -> "1.2.3.4"; bare IPs unchanged
    return request.client.host if request.client else "?"


def edge_ip(request) -> str:
    """The client address as the PLATFORM saw it. Azure App Service APPENDS the real peer to
    X-Forwarded-For, so the LAST hop is the one a caller cannot forge; the first hop is whatever the
    caller sent. Use this (not client_ip) wherever the limit is a control and not a courtesy."""
    # getlist + join: a caller can send a SECOND X-Forwarded-For header, and .get() returns the first.
    hops = [h.strip() for h in ",".join(request.headers.getlist("x-forwarded-for")).split(",") if h.strip()]
    if hops:
        return _strip_port(hops[-1])
    return request.client.host if request.client else "?"


_V4_PORT = re.compile(r"^(\d+\.\d+\.\d+\.\d+):\d+$")
_V6_PORT = re.compile(r"^\[([0-9A-Fa-f:.]+)\](?::\d+)?$")


def _strip_port(hop: str) -> str:
    """"1.2.3.4:5678" -> "1.2.3.4"; "[2001:db8::1]:5678" -> "2001:db8::1"; anything else unchanged,
    so the last group of a bare IPv6 address is never mistaken for a port."""
    m = _V4_PORT.match(hop) or _V6_PORT.match(hop)
    return m.group(1) if m else hop


_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)
_last_gc = [0.0]


def allow(key: str, limit: int, window_s: float) -> bool:
    """True if `key` is under `limit` events within the last `window_s`; records the event if so."""
    now = time.time()
    with _lock:
        q = _hits[key]
        cutoff = now - window_s
        while q and q[0] < cutoff:
            q.popleft()
        # opportunistic GC so idle clients don't leak entries forever
        if now - _last_gc[0] > 300:
            for k in [k for k, dq in _hits.items() if not dq or dq[-1] < cutoff]:
                if k != key:
                    _hits.pop(k, None)
            _last_gc[0] = now
        if len(q) >= limit:
            return False
        q.append(now)
        return True
