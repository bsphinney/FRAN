"""missing_sample_info is staff-only and never touches the database for anyone else.

Stubbed queries, no DB, no network.  Run:  python3 tests/test_missing_sample_info.py
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import main, mcp_server, mcp_server_auth, queries  # noqa: E402

seen = []


def fake(sql, params=None, tables=None, fetch="all", timeout_ms=None):
    seen.append((sql, params))
    if fetch == "one":
        return {"n": 7}
    return [{"real_search_name": "SomeCustomer_x", "n_missing": 3, "total_searches": 9}]


queries.query = fake
for who in (None, {"authorized": False, "has_principal": True, "email": "x@y"}):
    mcp_server_auth.set_auth(who)
    out = mcp_server_auth.missing_sample_info("abc")
    assert out.get("error") == "not authorized" and not seen, out

mcp_server_auth.set_auth({"authorized": True, "has_principal": True, "email": "staff@ucdavis.edu"})
out = mcp_server_auth.missing_sample_info("50%_a", limit=9999, offset=-5)
assert out["total_searches"] == 9 and out["n_runs_missing"] == 7
assert out["searches"][0]["real_search_name"] == "SomeCustomer_x" and "total_searches" not in out["searches"][0]
p = seen[0][1]
assert p["limit"] == 100 and p["offset"] == 0, p
assert p["like"] == "%50\\%\\_a%", p["like"]          # wildcards typed by the caller are literal
assert not hasattr(mcp_server, "missing_sample_info"), "must not exist on the public server"

# `claude mcp add` takes --header <header...>, which swallows a name and URL placed after it.
src = open(main.__file__).read()
assert "--transport http --header" not in src
print("all passed")
