"""Security headers, input validation on routes that call outside services, and bounded caches.

  * every response carries nosniff / Referrer-Policy / HSTS / Permissions-Policy; HTML also carries a
    Content-Security-Policy that allows the CDNs the pages load and nothing else;
  * a malformed peptide, accession, gene or an over-long wiki title is a 400 and makes NO outbound
    call (the outbound function is stubbed and asserted not called); a valid value still reaches it;
  * the caps on the caches that sit in front of those services evict, keep LRU order, and the wiki
    cache keeps its negative-result TTL.

No DB credential and no network: every outbound function is stubbed.

Run:  python3 tests/test_hardening.py
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
for k in ("FRAN_MCP_KEY_SECRET", "FRAN_MCP_OPEN", "FRAN_DEV_AUTH", "FRAN_DEV_INTERNAL"):
    os.environ.pop(k, None)
os.environ["FRAN_API_RATE"] = "100000"

from starlette.testclient import TestClient  # noqa: E402

from app import annotation, coverage, koina, lca, main  # noqa: E402
from app.boundedcache import BoundedCache  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


# ---- stubs for every outbound function the routes reach -------------------------------------------
calls = []


def _stub(name, ret=None):
    def f(*a, **k):
        calls.append(name)
        return ret
    return f


koina.predict = _stub("koina.predict", {"sequence": "X", "models": {}, "average": []})
koina.predict_flyability = _stub("koina.predict_flyability", {})
lca.peptide_lca = _stub("lca.peptide_lca")
lca.peptide_proteins = _stub("lca.peptide_proteins")
annotation.peptide_summary = _stub("annotation.peptide_summary")
annotation.gene_summary = _stub("annotation.gene_summary")
annotation.protein_summary = _stub("annotation.protein_summary")
annotation.fetch_wikipedia = _stub("annotation.fetch_wikipedia")
coverage.fetch_uniprot_sequence = _stub("coverage.fetch_uniprot_sequence", "")
# DB-backed helpers the routes call BEFORE/AFTER the outbound one: keep them off the (absent) database
main.queries.peptide_search_library = lambda *a, **k: None
main.queries.peptide_flyability = lambda *a, **k: None
main.queries.protein_card_stats = lambda *a, **k: {}
main.queries.protein_coverage_peptides = lambda *a, **k: {"peptides": []}
main.queries.protein_detail = lambda *a, **k: {"summary": {"gene": "G"}}


def hit(client, url):
    calls.clear()
    r = client.get(url)
    return r, list(calls)


with TestClient(main.app) as c:
    # ---- headers ---------------------------------------------------------------------------------
    for path in ("/", "/api/health", "/static/app.js", "/nope-404"):
        r = c.get(path)
        h = r.headers
        check(h.get("x-content-type-options") == "nosniff", f"{path}: X-Content-Type-Options nosniff")
        check(h.get("referrer-policy") == "strict-origin-when-cross-origin", f"{path}: Referrer-Policy")
        check(h.get("strict-transport-security") == "max-age=31536000", f"{path}: HSTS, no subdomains/preload")
        pp = h.get("permissions-policy", "")
        check(all(f in pp for f in ("camera=()", "microphone=()", "geolocation=()")), f"{path}: Permissions-Policy")
    r = c.get("/")
    csp = r.headers.get("content-security-policy", "")
    check(r.headers["content-type"].startswith("text/html") and csp, "/ (HTML) carries a Content-Security-Policy")
    for need in ("default-src 'self'", "object-src 'none'", "base-uri 'self'", "frame-ancestors 'self'",
                 "form-action 'self'", "https://cdn.tailwindcss.com", "https://cdn.jsdelivr.net",
                 "https://fonts.googleapis.com", "https://fonts.gstatic.com", "connect-src 'self'"):
        check(need in csp, f"CSP contains {need}")
    check("unsafe-eval" not in csp, "CSP does not allow unsafe-eval")
    check("content-security-policy" not in c.get("/api/health").headers, "JSON /api route: no CSP (HTML only)")
    check("integrity=" in r.text and 'crossorigin="anonymous"' in r.text, "index.html: Chart.js has SRI")
    r = c.get("/api/overview", headers={"X-Forwarded-For": "203.0.113.50"})
    check(r.headers.get("x-content-type-options") == "nosniff", f"/api/overview ({r.status_code}): headers present")

    # ---- bad input -> 400, no outbound call ------------------------------------------------------
    bad = [
        "/api/peptide/PEP%5BTIDEK/lca", "/api/peptide/PEPTIDE1/proteins", "/api/peptide/PEP%20TIDE/summary",
        "/api/peptide/" + "A" * 101 + "/predicted", "/api/peptide/PEPTIDE-K/flyability",
        "/api/peptide/PEPTIDEK/predicted?ce=nan", "/api/peptide/PEPTIDEK/predicted?ce=1e9",
        "/api/protein/" + "P" * 20001 + "/summary", "/api/protein/" + "P" * 20001 + "/card",
        "/api/protein/" + "P" * 20001 + "/coverage", "/api/protein/" + "P" * 20001,
        "/api/protein/P12345%01/summary", "/api/protein/P12345%01/card", "/api/protein/P12345%01",
        "/api/gene/" + "G" * 5001 + "/summary", "/api/gene/KRT1%01/summary", "/api/gene/KRT1%7F/summary",
        "/api/wiki?title=" + "t" * 201, "/api/wiki?title=a%00b", "/api/wiki?title=a%0Ab",
    ]
    for u in bad:
        r, made = hit(c, u)
        short = u if len(u) < 60 else u[:57] + "..."
        check(r.status_code == 400 and not made, f"400 and no outbound call: {short} (got {r.status_code}, calls {made})")
        check("detail" in (r.json() if r.headers["content-type"].startswith("application/json") else {}),
              f"  400 body is the usual JSON detail: {short}")

    # ---- good input still reaches the outbound function ------------------------------------------
    good = [
        ("/api/peptide/PEPTIDEK/lca", "lca.peptide_lca"),
        ("/api/peptide/peptidek/proteins", "lca.peptide_proteins"),
        ("/api/peptide/PEPTIDEK/summary", "annotation.peptide_summary"),
        ("/api/peptide/PEPTIDEK/predicted?charge=3&ce=30", "koina.predict"),
        ("/api/peptide/PEPTIDEK/flyability", "koina.predict_flyability"),
        ("/api/protein/P12345/summary", "annotation.protein_summary"),
        ("/api/protein/P12345-2;Q9Y6K9/summary", "annotation.protein_summary"),
        ("/api/protein/cRAP-P02768/summary", "annotation.protein_summary"),
        ("/api/protein/XP_012345678.1/summary", "annotation.protein_summary"),
        ("/api/protein/P12345/coverage", "coverage.fetch_uniprot_sequence"),
        ("/api/protein/P12345", "coverage.fetch_uniprot_sequence"),
        ("/api/gene/KRT1/summary", "annotation.gene_summary"),
        ("/api/gene/KRT1;KRT2/summary", "annotation.gene_summary"),
        # real corpus values (custom FASTAs, NCBI gene fields) are NEVER a 400 on shape
        ("/api/protein/%3EAigG1_G1-10%7C6666666.879387.peg.1010/summary", "annotation.protein_summary"),
        ("/api/protein/%3EAigG1_G1-10%7C6666666.879387.peg.101;%3EAigG1_G1-10%7C6666666.879387.peg.85/card",
         None),
        ("/api/protein/%3EAigG1_G1-10%7C6666666.879387.peg.1010/coverage", "coverage.fetch_uniprot_sequence"),
        ("/api/protein/%3EAigG1_G1-10%7C6666666.879387.peg.1010", "coverage.fetch_uniprot_sequence"),
        ("/api/gene/Symbols%3A%20no%20symbol%20available/summary", "annotation.gene_summary"),
        ("/api/gene/Na%28%2B%29H%28%2B%29/summary", "annotation.gene_summary"),
        ("/api/gene/5%27-3%27/summary", "annotation.gene_summary"),
        ("/api/gene/beta-1%2C4-galactosyltransferase/summary", "annotation.gene_summary"),
        ("/api/gene/anon-EST%3APosey268/summary", "annotation.gene_summary"),
        ("/api/wiki?title=Homo%20sapiens", "annotation.fetch_wikipedia"),
        ("/api/wiki?title=Canis%20lupus%20familiaris%20%28dog%29", "annotation.fetch_wikipedia"),
    ]
    for u, fn in good:
        r, made = hit(c, u)
        if fn is None:
            check(r.status_code != 400, f"real corpus id is not a 400: {u[:70]} (got {r.status_code})")
            continue
        check(r.status_code == 200 and fn in made, f"valid {u[:90]} -> 200 and reached {fn} (got {r.status_code}, {made})")

# ---- the in-function guards (what the MCP tools and internal callers hit) --------------------------
import urllib.request  # noqa: E402

opened = []
_orig_open = urllib.request.urlopen
urllib.request.urlopen = lambda *a, **k: (opened.append(a), (_ for _ in ()).throw(OSError("blocked")))[1]
try:
    importlib_reload = __import__("importlib").reload
    importlib_reload(koina); importlib_reload(lca); importlib_reload(annotation); importlib_reload(coverage)
    koina.predict("A" * 101, 2); koina.predict("PEP TIDE", 2); koina.predict("PEPTIDEK", 2, ce=float("nan"))
    koina.predict_flyability(["PEP TIDE", "X1Y"])
    lca.peptide_lca("A" * 101); lca.peptide_proteins("PEP/TIDE")
    annotation.fetch_uniprot_entry("P1/../../x"); annotation.fetch_wikipedia("x" * 300)
    coverage.fetch_uniprot_sequence("../etc/passwd")
    check(not opened, f"module functions refuse bad input before any urlopen (made {len(opened)})")
    check(len(koina._cache) == 0 and len(lca._cache) == 0 and len(lca._prot_cache) == 0
          and len(annotation._cache) == 0 and len(annotation._wiki_cache) == 0 and len(coverage._seq_cache) == 0,
          "and write nothing to any cache")
    lca.peptide_lca("PEPTIDEK")
    check(len(opened) == 1, "a valid peptide does reach urlopen (guard is not over-eager)")
finally:
    urllib.request.urlopen = _orig_open


# ---- real corpus ids with the REAL annotation/coverage code: the DB part renders (200), and the
# ---- outside lookup is skipped for an unsafe token / made with a safely quoted, encoded query --------
import urllib.parse  # noqa: E402

urls = []


def _fake_urlopen(req, timeout=None):
    urls.append(req.full_url if hasattr(req, "full_url") else str(req))
    raise OSError("blocked")


urllib.request.urlopen = _fake_urlopen
try:
    for m in (koina, lca, annotation, coverage):
        __import__("importlib").reload(m)
    _real_wiki = annotation.fetch_wikipedia
    annotation.fetch_wikipedia = lambda t: None            # the wiki lookups are not under test here
    if True:   # a client without the context manager: the lifespan (MCP session managers) runs only once
        c = TestClient(main.app)
        REAL_PG = ["%3EAigG1_G1-10%7C6666666.879387.peg.1010",
                   "%3EAigG1_G1-10%7C6666666.879387.peg.101;%3EAigG1_G1-10%7C6666666.879387.peg.85"]
        for pg in REAL_PG:
            for suffix in ("/summary", "/card", "/coverage", ""):
                urls.clear()
                r = c.get(f"/api/protein/{pg}{suffix}")
                check(r.status_code == 200 and not urls,
                      f"real protein group {pg[:28]}...{suffix or '/'} -> 200, no outside call (got {r.status_code}, {urls})")
        urls.clear()
        r = c.get("/api/protein/%3EAigG1_G1-10%7C6666666.879387.peg.1010/summary")
        check(r.json().get("summary") is None, "  an unlookupable id gives the usual 'no annotation' (summary null)")
        urls.clear()
        c.get("/api/protein/P12345/summary")
        check(any("rest.uniprot.org/uniprotkb/P12345.json" in u for u in urls), "a real accession still goes to UniProt")

        def search_queries():
            return [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query).get("query", [""])[0]
                    for u in urls if "/uniprotkb/search" in u]

        for gene, quoted in (("Symbols: no symbol available", '"Symbols: no symbol available"'),
                             ("Na(+)H(+)", '"Na(+)H(+)"'), ("5'-3'", '"5\'-3\'"'),
                             ("keratin,", '"keratin,"'),
                             ('x" OR gene:"y', '"x\\" OR gene:\\"y"'),        # a quote cannot close the phrase
                             ("a\\b", '"a\\\\b"')):                          # nor can a backslash escape it
            urls.clear(); annotation._ortho_cache.clear()
            r = c.get("/api/gene/" + urllib.parse.quote(gene, safe="") + "/summary")
            qs = search_queries()
            check(r.status_code == 200 and qs and qs[0] == f"gene:{quoted} AND reviewed:true AND organism_id:9606",
                  f"gene {gene!r}: 200, query is one quoted phrase (got {r.status_code}, {qs[:1]})")
            check(all(u.startswith("https://rest.uniprot.org/uniprotkb/search?format=json") and " " not in u
                      and '"' not in u for u in urls), f"  and the URL is urlencoded: {urls[0][:90] if urls else ''}")
        urls.clear(); annotation._ortho_cache.clear()
        annotation.fetch_reviewed_ortholog("Na(+)/H(+)", None)
        check(search_queries()[:1] == ['gene:"Na(+)/H(+)" AND reviewed:true AND organism_id:9606'],
              "gene with '/' (function level): one quoted phrase")
        urls.clear(); annotation._ortho_cache.clear()
        check(annotation.fetch_reviewed_ortholog("LOC123", None) is None and not urls,
              "a LOC placeholder gene with no protein name makes no outside call")
        urls.clear()
        check(annotation.fetch_reviewed_ortholog("g" * 301, None) is None and not urls,
              "an over-long gene is skipped, not sent")
finally:
    urllib.request.urlopen = _orig_open
    annotation.fetch_wikipedia = _real_wiki

# ---- bounded caches ---------------------------------------------------------------------------------
bc = BoundedCache(3)
for k in "abc":
    bc[k] = k.upper()
check(bc.get("a") == "A", "get returns the stored value")
bc["d"] = "D"                       # 'a' was just read, so 'b' is the least recently used
check("b" not in bc and "a" in bc and "d" in bc and len(bc) == 3, "evicts the least recently used past maxsize")
bc["z"] = None
check("z" in bc and bc["z"] is None and bc.get("z", "dflt") is None, "stores None (a cached miss) and tells it from absent")
check(bc.get("nope", "dflt") == "dflt" and "nope" not in bc, "absent key -> default, no insert")
try:
    bc["nope"]; check(False, "missing key raises KeyError")
except KeyError:
    check(True, "missing key raises KeyError")
big = BoundedCache(100)
for i in range(10_000):
    big[i] = i
check(len(big) == 100, "10,000 inserts leave 100 entries")
for name, cache, cap in (("koina._cache", koina._cache, 2048), ("annotation._cache", annotation._cache, 4096),
                         ("annotation._wiki_cache", annotation._wiki_cache, 2048),
                         ("annotation._ortho_cache", annotation._ortho_cache, 4096), ("lca._cache", lca._cache, 4096),
                         ("lca._prot_cache", lca._prot_cache, 512), ("coverage._seq_cache", coverage._seq_cache, 2048)):
    check(isinstance(cache, BoundedCache) and cache.maxsize == cap, f"{name} is a BoundedCache capped at {cap}")

# the wiki cache keeps its TTL semantics: a positive result is kept, a negative one expires
annotation._wiki_cache.clear()
n = []
annotation._wiki_summary = lambda t: (n.append(t), {"extract": "x"} if t == "Good" else None)[1]
annotation._wiki_opensearch = lambda q: None
annotation._gbif_blurb = lambda q: None
annotation.fetch_wikipedia("Good"); annotation.fetch_wikipedia("Good")
check(n.count("Good") == 1, "wiki: a positive result is served from cache")
annotation.fetch_wikipedia("Nothing"); annotation.fetch_wikipedia("Nothing")
check(n.count("Nothing") == 1, "wiki: a negative result is served from cache inside the TTL")
out, ts = annotation._wiki_cache["Nothing"]
annotation._wiki_cache["Nothing"] = (out, ts - annotation._WIKI_NEG_TTL - 1)
annotation.fetch_wikipedia("Nothing")
check(n.count("Nothing") == 2, "wiki: a negative result expires after the TTL and is looked up again")

print()
# A gene: search also matches synonyms, and UniProt ranks FBF1 (synonym "ALB") before albumin.
_res = [{"primaryAccession": "Q8TES7", "genes": [{"geneName": {"value": "FBF1"}}]},
        {"primaryAccession": "P02768", "genes": [{"geneName": {"value": "ALB"}}]}]
check([r["primaryAccession"] for r in annotation._primary_gene_first(_res, "alb")] == ["P02768", "Q8TES7"],
      "gene lookup: the entry whose PRIMARY gene name matches goes first")
check([r["primaryAccession"] for r in annotation._primary_gene_first(_res, "XYZ")] == ["Q8TES7", "P02768"],
      "gene lookup: with no primary-name match UniProt's order is kept")
check(annotation._primary_gene_first([{"primaryAccession": "A"}, {}], "ALB") == [{"primaryAccession": "A"}, {}],
      "gene lookup: entries without gene data do not raise")

if FAILS:
    print(f"{len(FAILS)} FAILED")
    sys.exit(1)
print("all passed")
