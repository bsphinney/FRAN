"""The public MCP server (/mcp) must redact exactly as the REST API does.

The REST layer returns through ok() -> privacy.redact, which replaces raw acquisition paths and
search names (they encode customer, sample and project) with hashed labels. Until 0.26.1 the MCP
tools returned through _safe() alone, so an anonymous caller of list_searches / peptide_detail /
protein_detail on /mcp received the real search names and full raw paths.

This file checks, with stubbed queries (no DB, no network):
  * every tool on the PUBLIC server hashes search_name and raw_path, at any nesting depth;
  * on /mcp-auth the re-exposed public tools hash for an anonymous or non-allow-listed caller and
    show real names only to an allow-listed one.

TEETH: the same rows pushed through _safe() alone still contain the real names, so a green run
means the redaction is doing the work.

Run:  python3 tests/test_mcp_redaction.py
"""
import json, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import mcp_server, mcp_server_auth, queries  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


REAL_NAME = "SpNd_SomeCustomer-hoSa-plasma_jan26"
REAL_PATH = "/nfs/lssc0/flinders/proteomics/Data/lab/service/SomeCustomer/run01.d"
ROWS = {"rows": [{"search_name": REAL_NAME, "n_raw_files": 3,
                  "runs": [{"raw_path": REAL_PATH, "search_name": REAL_NAME}]}], "total": 1}

for fn in ("overview_counts", "search_proteins", "search_peptides", "protein_detail",
           "peptide_detail", "gene_detail", "list_searches"):
    setattr(queries, fn, lambda *a, **k: json.loads(json.dumps(ROWS)))

CALLS = [("corpus_overview", ()), ("search_proteins", ("ALB",)), ("search_peptides", ("LVNEVTEFAK",)),
         ("protein_detail", ("P02768",)), ("peptide_detail", ("LVNEVTEFAK",)),
         ("gene_detail", ("ALB",)), ("list_searches", ())]


def leaks(out):
    s = json.dumps(out)
    return REAL_NAME in s or REAL_PATH in s or "SomeCustomer" in s


check(leaks(mcp_server._safe(ROWS)), "teeth: _safe() alone leaves the real names in place")

for name, args in CALLS:
    out = getattr(mcp_server, name)(*args)
    check(not leaks(out), f"/mcp {name}: no real search name or raw path")
    check("search-" in json.dumps(out) and "run-" in json.dumps(out),
          f"/mcp {name}: hashed labels present")

for label, decision in (("anonymous", None),
                        ("not allow-listed", {"authorized": False, "has_principal": True, "email": "x@y"})):
    mcp_server_auth.set_auth(decision)
    for name, args in CALLS:
        check(not leaks(getattr(mcp_server_auth, name)(*args)), f"/mcp-auth {name} ({label}): redacted")

mcp_server_auth.set_auth({"authorized": True, "has_principal": True, "email": "staff@ucdavis.edu"})
check(leaks(mcp_server_auth.list_searches()), "/mcp-auth list_searches (allow-listed): real names shown")
mcp_server_auth.set_auth(None)

# A tool added later must not skip the redaction: no bare `return _safe(` in either server.
import re  # noqa: E402
_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
for _f in ("mcp_server.py", "mcp_server_auth.py"):
    _src = open(os.path.join(_root, _f)).read()
    check(not re.search(r"return\s+_safe\(", _src), f"{_f}: no tool returns through _safe() alone")

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    sys.exit(1)
print("all passed")
