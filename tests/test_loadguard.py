"""Concurrency caps: a client's requests queue past its limit, and are refused only after the wait."""
import asyncio
import json

import pytest

from app.loadguard import LoadGuard


class _App:
    """A stand-in app that holds each request until released, and records the peak in flight."""

    def __init__(self):
        self.now = self.peak = self.served = 0
        self.release = asyncio.Event()

    async def __call__(self, scope, receive, send):
        self.now += 1
        self.peak = max(self.peak, self.now)
        await self.release.wait()
        self.now -= 1
        self.served += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    """Keys fran_staff* resolve as staff, fran_ok* as approved; anything else is not a key."""
    from app import mcp_keys

    def resolve(k):
        if k and k.startswith("fran_staff"):
            return (k + "@x", "staff")
        if k and k.startswith("fran_ok"):
            return (k + "@x", "approved")
        return None
    monkeypatch.setattr(mcp_keys, "resolve_key", resolve)


def _scope(path="/api/search", method="GET", key=None, ip="1.2.3.4"):
    headers = [(b"x-forwarded-for", f"9.9.9.9, {ip}:5555".encode())]
    if key:
        headers.append((b"x-fran-key", key.encode()))
    return {"type": "http", "path": path, "method": method, "headers": headers, "client": ("10.0.0.1", 1)}


async def _call(guard, scope):
    out = []

    async def send(m):
        out.append(m)

    async def receive():
        return {"type": "http.request", "body": b""}

    await guard(scope, receive, send)
    return out[0]["status"], out


def _guard(monkeypatch, app, **env):
    for k, v in {"FRAN_API_CONCURRENCY_KEY": 2, "FRAN_API_CONCURRENCY": 8,
                 "FRAN_API_CONCURRENCY_TOTAL": 12, "FRAN_API_QUEUE_WAIT": 0.2, **env}.items():
        monkeypatch.setenv(k, str(v))
    return LoadGuard(app)


def test_keyed_client_runs_two_at_a_time_and_all_finish(monkeypatch):
    async def go():
        app = _App(); g = _guard(monkeypatch, app, FRAN_API_QUEUE_WAIT=5)
        tasks = [asyncio.create_task(_call(g, _scope(key="fran_ok1"))) for _ in range(7)]
        await asyncio.sleep(0.05)
        assert app.now == 2                      # five are waiting, not refused
        app.release.set()
        res = await asyncio.gather(*tasks)
        assert [s for s, _ in res] == [200] * 7 and app.peak == 2 and app.served == 7
        assert g._clients == {}                  # nothing left behind
    asyncio.run(go())


def test_refused_with_429_when_no_slot_frees(monkeypatch):
    async def go():
        app = _App(); g = _guard(monkeypatch, app)
        tasks = [asyncio.create_task(_call(g, _scope(key="fran_ok1"))) for _ in range(3)]
        await asyncio.sleep(0.4)                 # longer than the 0.2 s wait
        late = [t for t in tasks if t.done()]
        assert len(late) == 1
        status, out = late[0].result()
        assert status == 429 and dict(out[0]["headers"])[b"retry-after"] == b"5"
        assert "one at a time" in json.loads(out[1]["body"])["detail"]
        app.release.set()
        await asyncio.gather(*tasks)
        assert app.served == 2 and app.peak == 2
    asyncio.run(go())


def test_clients_do_not_block_each_other_but_the_total_holds(monkeypatch):
    async def go():
        app = _App(); g = _guard(monkeypatch, app, FRAN_API_CONCURRENCY_TOTAL=3)
        tasks = [asyncio.create_task(_call(g, _scope(key=f"fran_ok{i}"))) for i in range(5)]
        await asyncio.sleep(0.4)
        done = [t.result()[0] for t in tasks if t.done()]
        assert done == [503, 503] and app.now == 3
        app.release.set()
        await asyncio.gather(*tasks)
        assert app.peak == 3
    asyncio.run(go())


def test_browser_without_a_key_gets_the_wider_limit_by_edge_address(monkeypatch):
    async def go():
        app = _App(); g = _guard(monkeypatch, app, FRAN_API_QUEUE_WAIT=5)
        a = [asyncio.create_task(_call(g, _scope(ip="1.2.3.4"))) for _ in range(10)]
        b = [asyncio.create_task(_call(g, _scope(ip="5.6.7.8"))) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert app.now == 8 + 3                  # first address capped at 8; the other unaffected
        app.release.set()
        await asyncio.gather(*a, *b)
    asyncio.run(go())


def test_what_is_guarded():
    g = LoadGuard.guarded
    assert g(_scope("/api/search")) and g(_scope("/api/protein/P12345"))
    assert not g(_scope("/api/health")) and not g(_scope("/api/counts")) and not g(_scope("/api/me"))
    assert not g(_scope("/")) and not g(_scope("/static/app.js"))
    assert g(_scope("/mcp-auth/", "POST")) and g(_scope("/mcp", "POST"))
    assert not g(_scope("/mcp-auth/", "GET"))    # the event stream must not hold a slot
    assert not g(_scope("/mcp-key", "POST"))     # a page, not the MCP mount


def test_unguarded_paths_pass_straight_through(monkeypatch):
    async def go():
        app = _App(); app.release.set(); g = _guard(monkeypatch, app, FRAN_API_CONCURRENCY=1)
        res = await asyncio.gather(*[_call(g, _scope("/api/health")) for _ in range(20)])
        assert all(s == 200 for s, _ in res)
    asyncio.run(go())


def test_slot_is_returned_when_the_app_raises(monkeypatch):
    async def boom(scope, receive, send):
        raise RuntimeError("x")

    async def go():
        g = _guard(monkeypatch, boom)
        for _ in range(5):
            try:
                await _call(g, _scope(key="fran_ok1"))
            except RuntimeError:
                pass
        assert g._clients == {} and g._all.busy == 0
    asyncio.run(go())


def test_zero_turns_a_cap_off(monkeypatch):
    async def go():
        app = _App(); g = _guard(monkeypatch, app, FRAN_API_CONCURRENCY_KEY=0, FRAN_API_CONCURRENCY_TOTAL=0)
        tasks = [asyncio.create_task(_call(g, _scope(key="fran_ok1"))) for _ in range(30)]
        await asyncio.sleep(0.05)
        assert app.now == 30
        app.release.set(); await asyncio.gather(*tasks)
    asyncio.run(go())


def test_heavy_routes_run_one_per_client_and_two_in_total(monkeypatch):
    """The 2026-12-28 shape: one keyless address asking for the comparison of many runs at once."""
    async def go():
        app = _App(); g = _guard(monkeypatch, app, FRAN_API_QUEUE_WAIT=5)
        one = [asyncio.create_task(_call(g, _scope(f"/api/engines/run/run{i}/all"))) for i in range(8)]
        await asyncio.sleep(0.05)
        assert app.now == 1                                  # 8 asked, 1 runs, 7 wait
        others = [asyncio.create_task(_call(g, _scope("/api/engines/run/x", ip=f"7.7.7.{i}"))) for i in range(4)]
        await asyncio.sleep(0.05)
        assert app.now == 2                                  # heavy total, whoever is asking
        light = asyncio.create_task(_call(g, _scope("/api/search")))   # same address, ordinary call
        await asyncio.sleep(0.05)
        assert app.now == 3                                  # not held up by its own heavy queue
        app.release.set()
        res = await asyncio.gather(*one, *others, light)
        assert all(s == 200 for s, _ in res) and app.peak == 3 and g._clients == {}
    asyncio.run(go())


def test_real_app_has_the_guard_and_serves_exempt_and_static_paths():
    from app.main import app
    names = [m.cls.__name__ for m in app.user_middleware]
    assert "LoadGuard" in names and names.index("_SecurityHeaders") < names.index("LoadGuard")


class _Big:
    """Answers every request with `size` bytes in two body messages."""
    def __init__(self, size):
        self.size, self.served = size, 0

    async def __call__(self, scope, receive, send):
        self.served += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"x" * (self.size // 2), "more_body": True})
        await send({"type": "http.response.body", "body": b"x" * (self.size - self.size // 2)})


def test_daily_byte_allowance_stops_a_patient_client(monkeypatch):
    async def go():
        app = _Big(400 * 1024); g = _guard(monkeypatch, app, FRAN_API_DAILY_MB=1)
        codes = [(await _call(g, _scope()))[0] for _ in range(6)]      # one at a time, never a burst
        assert codes == [200, 200, 200, 429, 429, 429] and app.served == 3
        status, out = await _call(g, _scope())
        assert int(dict(out[0]["headers"])[b"retry-after"]) > 3600
        assert "allowance" in json.loads(out[1]["body"])["detail"]
        assert (await _call(g, _scope(ip="5.6.7.8")))[0] == 200           # someone else is unaffected
        assert (await _call(g, _scope("/api/health")))[0] == 200          # the polls still answer
    asyncio.run(go())


def test_daily_request_allowance(monkeypatch):
    async def go():
        app = _Big(10); g = _guard(monkeypatch, app, FRAN_API_DAILY_REQUESTS=4)
        assert [(await _call(g, _scope()))[0] for _ in range(6)] == [200] * 4 + [429] * 2
    asyncio.run(go())


def test_allowance_comes_back_after_24_hours(monkeypatch):
    async def go():
        import app.loadguard as lg
        clock = [1_000_000.0]
        monkeypatch.setattr(lg.time, "time", lambda: clock[0])
        g = _guard(monkeypatch, _Big(10), FRAN_API_DAILY_REQUESTS=2)
        assert [(await _call(g, _scope()))[0] for _ in range(3)] == [200, 200, 429]
        clock[0] += 23 * 3600
        assert (await _call(g, _scope()))[0] == 429
        clock[0] += 2 * 3600
        assert (await _call(g, _scope()))[0] == 200
    asyncio.run(go())


def test_a_made_up_key_does_not_mint_a_fresh_allowance(monkeypatch):
    async def go():
        g = _guard(monkeypatch, _Big(10), FRAN_API_DAILY_REQUESTS=3)
        codes = [(await _call(g, _scope(key=f"fran_invented{i}")))[0] for i in range(6)]
        assert codes == [200, 200, 200, 429, 429, 429]                   # all counted as one address
        assert all(k.startswith("ip:") for k in g._spent)
    asyncio.run(go())


def test_tiers_have_their_own_allowances_and_ids_do_not_hold_the_key(monkeypatch):
    async def go():
        g = _guard(monkeypatch, _Big(600 * 1024), FRAN_API_DAILY_MB=1, FRAN_API_DAILY_MB_KEY=2,
                   FRAN_API_DAILY_MB_STAFF=3)
        n = {}
        for name, key in (("ip", None), ("key", "fran_ok1"), ("staff", "fran_staff1")):
            n[name] = [(await _call(g, _scope(key=key)))[0] for _ in range(8)].count(200)
        assert n == {"ip": 2, "key": 4, "staff": 6}
        assert not any("fran_" in k for k in g._spent)
    asyncio.run(go())


def test_default_allowances(monkeypatch):
    for k in ("FRAN_API_DAILY_MB", "FRAN_API_DAILY_REQUESTS", "FRAN_API_DAILY_MB_KEY", "FRAN_API_DAILY_MB_STAFF"):
        monkeypatch.delenv(k, raising=False)
    t = LoadGuard(None).tiers
    mb = 1024 * 1024
    assert t["ip"][1:] == (25 * mb, 5000) and t["key"][1] == 250 * mb and t["staff"][1] == 1000 * mb
