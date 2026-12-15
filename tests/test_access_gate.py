"""Programmatic access is by approval.

  * /mcp and /mcp-auth refuse a caller with no valid X-FRAN-Key (403, never 401) while the gate is on;
  * a STAFF key (FRAN_ALLOWED_USERS) is admitted to both and is authorized on /mcp-auth;
  * an APPROVED key (FRAN_API_USERS) is admitted to both but is NOT authorized for confidential tools;
  * removing an email from the list revokes its key at once;
  * with no key secret configured the gate is off (a fresh install keeps its open public MCP);
  * /api/* answers 429 once one address passes the anonymous limit, an approved key gets the higher
    limit, and an address a caller types into X-Forwarded-For does not buy a fresh allowance;
  * /api/internal/access-keys is refused to a non-staff caller.

No DB credential and no network: nothing here reaches a query.

Run:  python3 tests/test_access_gate.py
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["FRAN_MCP_KEY_SECRET"] = "test-secret-not-a-real-one"
os.environ["FRAN_ALLOWED_USERS"] = "staff@example.edu"
os.environ["FRAN_API_USERS"] = "approved@example.org, second@example.org"
os.environ["FRAN_API_RATE"] = "5"
os.environ["FRAN_API_KEY_RATE"] = "9"
for k in ("FRAN_MCP_OPEN", "FRAN_DEV_AUTH", "FRAN_DEV_INTERNAL"):
    os.environ.pop(k, None)

from starlette.testclient import TestClient  # noqa: E402

from app import main, mcp_keys, mcp_server_auth  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


STAFF = mcp_keys.derive_key("staff@example.edu")
APPROVED = mcp_keys.derive_key("approved@example.org")
STRANGER = mcp_keys.derive_key("stranger@example.org")
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
HDR = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

seen = []
_orig = mcp_server_auth.set_auth
mcp_server_auth.set_auth = lambda d: (seen.append(d), _orig(d))[1]

with TestClient(main.app) as c:
    def mcp(path, key=None):
        h = dict(HDR)
        if key:
            h["X-FRAN-Key"] = key
        return c.post(path, json=LIST, headers=h)

    check(mcp_keys.gate_enabled(), "gate is on when a key secret is configured")
    for path in ("/mcp/", "/mcp-auth/"):
        r = mcp(path)
        check(r.status_code == 403, f"{path} no key -> 403 (got {r.status_code})")
        check(mcp(path, STRANGER).status_code == 403, f"{path} key of an unlisted email -> 403")
        check(mcp(path, "fran_garbage").status_code == 403, f"{path} malformed key -> 403")
        check(mcp(path, STAFF).status_code == 200, f"{path} staff key -> 200")
        check(mcp(path, APPROVED).status_code == 200, f"{path} approved key -> 200")
    check("X-FRAN-Key" in mcp("/mcp/").text, "the refusal says how to get access")

    seen.clear(); mcp("/mcp-auth/", STAFF)
    check(seen and seen[-1]["authorized"] is True, "/mcp-auth staff key is authorized for confidential tools")
    seen.clear(); mcp("/mcp-auth/", APPROVED)
    check(seen and seen[-1]["authorized"] is False, "/mcp-auth approved key is NOT authorized for confidential tools")

    os.environ["FRAN_API_USERS"] = "second@example.org"
    check(mcp("/mcp/", APPROVED).status_code == 403, "removing an email from FRAN_API_USERS revokes its key")
    os.environ["FRAN_API_USERS"] = "approved@example.org, second@example.org"

    # replacing ONE person's key: a generation suffix on the entry gives a new key, kills the old one,
    # and leaves everyone else's alone
    os.environ["FRAN_API_USERS"] = "approved@example.org/2, second@example.org"
    NEW = mcp_keys.derive_key("approved@example.org/2")
    check(NEW != APPROVED and mcp("/mcp/", NEW).status_code == 200, "entry with /2 suffix: a new key that works")
    check(mcp("/mcp/", APPROVED).status_code == 403, "entry with /2 suffix: the old key is dead")
    check(mcp("/mcp/", mcp_keys.derive_key("second@example.org")).status_code == 200,
          "entry with /2 suffix: other people's keys are untouched")
    r = c.get("/api/internal/access-keys", params={"email": "approved@example.org/2"})
    check(r.status_code == 404, "access-keys still refuses a non-staff caller for a suffixed entry")
    os.environ["FRAN_API_USERS"] = "approved@example.org, second@example.org"

    os.environ["FRAN_MCP_OPEN"] = "1"
    check(mcp("/mcp/").status_code == 200, "FRAN_MCP_OPEN=1 turns the gate off")
    os.environ.pop("FRAN_MCP_OPEN")
    secret = os.environ.pop("FRAN_MCP_KEY_SECRET")
    check(not mcp_keys.gate_enabled() and mcp("/mcp/").status_code == 200,
          "no key secret -> gate off, public MCP stays open (fresh install)")
    os.environ["FRAN_MCP_KEY_SECRET"] = secret

    # ---- REST rate limit (limit 5/min anonymous, 9/min per approved key in this test)
    def hit(xff, key=None):
        h = {"X-Forwarded-For": xff}
        if key:
            h["X-FRAN-Key"] = key
        return c.get("/api/overview", headers=h).status_code

    codes = [hit("203.0.113.9:4444") for _ in range(7)]
    check(codes[:5] == [200] * 5 and codes[5:] == [429, 429], f"anonymous: 5 allowed then 429 (got {codes})")
    check(hit("198.51.100.7:1") == 200, "a different address has its own allowance")
    check(hit("10.9.9.9, 203.0.113.9:5555") == 429,
          "a forged first hop in X-Forwarded-For does not buy a fresh allowance")
    kc = [hit("203.0.113.9:4444", APPROVED) for _ in range(11)]
    check(kc[:9] == [200] * 9 and kc[9:] == [429, 429], f"approved key: its own, higher limit (got {kc})")
    r = c.get("/api/overview", headers={"X-Forwarded-For": "203.0.113.9:1"})
    check(r.status_code == 429 and r.headers.get("retry-after") == "60", "429 carries Retry-After")
    check(c.get("/health", headers={"X-Forwarded-For": "203.0.113.9:1"}).status_code == 200,
          "only /api/* is rate-limited")
    for poll in ("/api/health", "/api/counts", "/api/me"):
        check(c.get(poll, headers={"X-Forwarded-For": "203.0.113.9:1"}).status_code != 429,
              f"{poll} (polled by every open tab) is not counted")
    # two X-Forwarded-For headers: the caller's own first, the platform's last
    r = c.get("/api/overview", headers=[("X-Forwarded-For", "10.1.1.1"), ("X-Forwarded-For", "203.0.113.9:7")])
    check(r.status_code == 429, "a second X-Forwarded-For header does not buy a fresh allowance")
    from app import ratelimit as _rl
    check(_rl._strip_port("1.2.3.4:5678") == "1.2.3.4" and _rl._strip_port("[2001:db8::1]:5678") == "2001:db8::1"
          and _rl._strip_port("2001:db8::1") == "2001:db8::1" and _rl._strip_port("2001:db8::6") == "2001:db8::6",
          "port stripping: IPv4:port and [IPv6]:port only; a bare IPv6 address is left whole")

    r = c.get("/api/internal/access-keys", headers={"X-Forwarded-For": "192.0.2.50:1"})
    check(r.status_code == 404, f"/api/internal/access-keys refuses a non-staff caller (got {r.status_code})")

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    sys.exit(1)
print("all passed")
