"""
DE-LIMP Corpus Browser — FastAPI backend.

A modern, read-only window onto the live PG Farm `delimp` proteomics corpus.
Connects to the LIVE DB so newly-ingested searches/precursors appear on refresh.
All DB access goes through app.db (public-layer allowlist, read-only,
parameterized). No raw user SQL ever reaches the database.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db, queries, validate
from .mcp_server import build_mcp_app, mcp_lifespan
from .mcp_server_auth import build_mcp_auth_app, mcp_auth_lifespan

BASE = Path(__file__).parent
def _build_sha() -> str | None:
    """The git sha of the artifact actually running, or None when running from a source tree.

    WHY THIS EXISTS. Until 2026-09-25 nothing served by this app identified the BUILD. /version
    reported APP_VERSION, a constant in this file, so a deploy could only be verified by comparing
    a version string to itself -- and deploy.yml said so: "a version-equality health gate is a
    tautology when APP_VERSION was not bumped -- it can pass against the OLD process." Every
    test-only or bug-fix deploy, which is most of them, was therefore unverifiable: the gate passed
    whether the new code was live or the old process was still serving.

    The packaging step writes app/BUILD_SHA into the zip. Absent -- a local run, an editable
    checkout -- this returns None and /version simply omits the field, so development is unaffected
    and the gate distinguishes "no build stamp" from "the wrong build".
    """
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "BUILD_SHA")) as fh:
            return (fh.read().strip() or None)
    except OSError:
        return None


BUILD_SHA = _build_sha()

APP_VERSION = "0.27.6"  # 0.27.6: no-key daily allowance lowered to 25 MB / 5,000 requests. 0.27.5: concurrency caps on /api and MCP tool calls (app/loadguard.py): requests queue per client and in total, heavy engine-comparison routes run one per client; slow requests are logged, and each client has a rolling 24-hour allowance in bytes and requests. 0.27.4: staff MCP tool missing_sample_info lists searches whose runs have no tissue; the `claude mcp add` command on /mcp-key puts the name and URL before --header (the old order failed). 0.27.3: protein page reads its peptide list from the precomputed delimp_protein_peptides (albumin took 79 s live and rendered 0 peptides); live query is the fallback. 0.27.2: gene lookups prefer the UniProt entry whose primary gene name matches (ALB gave FBF1, which lists ALB as a synonym). 0.27.1: security response headers (CSP, HSTS, nosniff, referrer, permissions), SRI on Chart.js; routes that call outside services validate input (400) and their caches are bounded. 0.27.0: MCP access is by key (staff, or approved in FRAN_API_USERS); per-address rate limit on /api/*; DB error text no longer returned to clients. 0.26.1: public MCP tools redact search names and raw paths as the REST API does (they returned real names to anonymous callers). 0.26.0: lane-backed DIA-NN XICs from blob; readable merged mod names; substring search via trigram index (once built); search-page coverage + MaxLFQ heatmap; FRAN-QC page
                        #         on every peptide — intensity_log2 has no writer and is entirely
                        #         NULL corpus-wide, so the log is now derived from `intensity`.
                        # 0.18.0: cross-engine comparison page (#engines) — agreement funnel,
                        # quant r2 vs scale offset, accession-level protein matching, charge/IL
                        # miscounts, and the shared-vs-unique depth profile. Four engines now in
                        # the corpus (Spectronaut, DIA-NN, FragPipe, Radiant).
                        # 0.17.5: intro trimmed to the pitch, the ML line and the quote
# 0.16.3: protein coverage uses the exact protein_group filter, not a heuristic
# 0.16.2: species count no longer splits one organism in two on a NULL taxon
# 0.16.1: predicted-spectrum overlay names the REAL engine, not always DIA-NN
# 0.16.0: measured-spectrum panel picks the MODAL charge's most intense
                        #         high-confidence acquisition (best_q_value is NULL for ~99.9% of the
                        #         corpus, so the old ORDER BY was a tie -> arbitrary +1 spectra) and
                        #         gains a per-charge selector; +charge-state abundance pane (detection
                        #         share vs signal share); peptide card reports iRT/RT median+IQR
                        #         instead of outlier-driven min-max; LCA rank list refreshed for
                        #         Unipept's superkingdom->domain rename (+ the sub/super ranks it now
                        #         returns) which had emptied lineages; +peptide_observed_spectrum MCP
                        #         tool (rate-limited, one peptide per call) on /mcp and /mcp-auth.
                        # 0.15.0: peptide search resolves a full sequence via the stripped_seq btree
                        #         across all I/L spellings (I/L are isobaric, so the corpus stores only
                        #         the FASTA's letter — AAQEEYLKR now finds AAQEEYIKR); the unindexed
                        #         substring scan no longer double-runs its own timeout, and a degraded
                        #         search says so instead of rendering "No peptides match".
                        # 0.14.8: honest proteome stat — "% of genes (cumulative)" + isoform-level %;
                        #         +Taxonomic-breadth-by-run-count chart on the species overview.
                        # 0.13.0: rich lab/customer page — search stats (most-identified proteins,
                        # organisms, totals), submission topics (description/prep), + PI profile banner
                        # (grants/website/photo from delimp_pi_profile enrichment).
                        # 0.12.0: Collaborators re-keyed on service_customer; customer/lab pages show
                        # submission data-status (analyzed/on-share/not-ingested) from the AI disk-match;
                        # institutions merged (UC Davis variants) + college/department on UC Davis labs
APP_VERSION_NOTE = "0.11.0: /mcp-auth gated by per-user API key (X-FRAN-Key). " \
                   "0.10.1: OAuth metadata resource=App ID URI + scope (fix AADSTS9010010)"
                        # 0.9.3: MCP host-header fix (allow public host). 0.9.2: +/mcp, protein-search fix

# Entra (Azure AD) tenant that issues the tokens Easy Auth validates — its OIDC issuer is the
# authorization server Claude Code discovers via the Protected Resource Metadata document below.
ENTRA_TENANT_ID = os.environ.get("FRAN_ENTRA_TENANT_ID", "a8046f64-66c0-4f00-9046-c8daf92ff62b")
# Public origin of this deployment (the resource identifier Claude Code authenticates against).
PUBLIC_ORIGIN = os.environ.get("FRAN_PUBLIC_ORIGIN", "https://fran.stan-proteomics.org").rstrip("/")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """App lifespan. EACH mounted MCP StreamableHTTP session manager (public /mcp + authenticated
    /mcp-auth) REQUIRES its task group to be running for the lifetime of the app (else requests raise
    "Task group is not initialized"). Run both here via an AsyncExitStack."""
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(mcp_lifespan(app))
        await stack.enter_async_context(mcp_auth_lifespan(app))
        yield


app = FastAPI(title="DE-LIMP Corpus Browser", version=APP_VERSION, lifespan=_lifespan)

app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

# Read-only MCP server (Streamable HTTP) at /mcp — wraps the PUBLIC queries.py functions as tools so
# an MCP client (e.g. Claude Code) can query the corpus. PUBLIC-only: MCP requests don't set an
# internal scope, so the db allowlist keeps them on the public layer (see app/mcp_server.py).
_ACCESS_DENIED = {
    "error": "access key required",
    "detail": ("Programmatic access to FRAN (MCP tools and bulk API use) is by approval. The website "
               "itself needs no key. To request a key, contact the UC Davis Proteomics Core "
               "(see the repository README), then send it in the X-FRAN-Key header."),
}


async def _deny(scope, receive, send):
    # 403, never 401: a 401 makes MCP clients start an OAuth discovery flow this server does not offer.
    await JSONResponse(_ACCESS_DENIED, status_code=403)(scope, receive, send)


def _log_key_use(email: str, tier: str, where: str) -> None:
    import logging
    logging.getLogger("fran.access").info("key use: %s (%s) %s", email, tier, where)


class _McpPublicGate:
    """ASGI wrapper around the public /mcp app. While the gate is on (mcp_keys.gate_enabled) a request
    needs a valid X-FRAN-Key -- staff or approved -- and anything else gets a 403. Tools on this server
    always redact, whoever calls."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from . import mcp_keys, privacy
        db.set_scope(None)
        privacy.set_reveal(False)
        if mcp_keys.gate_enabled():
            who = mcp_keys.resolve_key(Request(scope, receive).headers.get("x-fran-key"))
            if who is None:
                await _deny(scope, receive, send)
                return
            _log_key_use(who[0], who[1], "/mcp")
        await self.app(scope, receive, send)


app.mount("/mcp", _McpPublicGate(build_mcp_app()))


# ---------------------------------------------------------------------------
# AUTHENTICATED / CONFIDENTIAL MCP server at /mcp-auth (see app/mcp_server_auth.py).
# The mounted MCP ASGI app is wrapped by an ASGI middleware that runs PER REQUEST, BEFORE the MCP app:
# it decides whether THIS caller may see the confidential layer and records that decision in the MCP
# server's _auth_ctx ContextVar (which, under stateless_http=True, propagates into tool execution).
#
# AUTH IS A SIMPLE PER-USER API KEY (the primary path):
#   * header `X-FRAN-Key: fran_…` → mcp_keys.email_for_key() matches it against derive_key(e) for every
#     e in FRAN_ALLOWED_USERS. A match grants the confidential ("full") scope for this request.
#   * The key is a CUSTOM header, so it rides straight past Azure EasyAuth (which only touches the
#     standard Authorization header / its /.auth/* routes) — no Entra token, no OAuth flow.
# We ALSO keep the legacy EasyAuth-principal path working: if a verified, allowlisted
# X-MS-CLIENT-PRINCIPAL is present (a logged-in core-staff browser session reaching /mcp-auth), grant
# confidential too. The key is the primary path; the principal is the fallback.
#
# NO OAUTH, NO 401. The Entra-OAuth-via-Claude-Code flow is abandoned (Claude Code needs the discovery
# `resource` to equal the server URL, which Entra won't accept as a token resource). A missing/invalid
# key is NOT an error: the request simply runs at the PUBLIC tier (the internal tools self-return a
# clean "not authorized" result; the 7 public tools keep working). We never return 401 here.
class _McpAuthGate:
    """ASGI wrapper around the /mcp-auth MCP app: per-request key/principal check + ContextVar.
    Never 401s — no key just means public tier."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from . import auth, db, mcp_keys, privacy
        from .mcp_server_auth import set_auth

        request = Request(scope, receive)
        # SECURITY (bug-sec #1): mounted ASGI sub-apps skip the parent http middleware that resets the
        # DB scope per request, and the MCP session manager's task group is app-lifetime — so a prior
        # authorized request's db.set_internal(True)/reveal could bleed into this one. Reset to the
        # PUBLIC baseline before dispatch in EVERY branch; authorized tools re-elevate via _require_internal().
        db.set_scope(None)
        privacy.set_reveal(False)
        # (1) PRIMARY: per-user API key in the custom X-FRAN-Key header (rides past EasyAuth untouched).
        who = mcp_keys.resolve_key(request.headers.get("x-fran-key"))
        if who and who[1] == "staff":
            _log_key_use(who[0], "staff", "/mcp-auth")
            set_auth({"authorized": True, "has_principal": True, "email": who[0]})
            await self.app(scope, receive, send)
            return
        if who:
            # An APPROVED (non-staff) key: the public tools only, redacted. Never the confidential ones.
            _log_key_use(who[0], "approved", "/mcp-auth")
            set_auth({"authorized": False, "has_principal": True, "email": who[0]})
            await self.app(scope, receive, send)
            return
        # (2) FALLBACK: a verified, allowlisted EasyAuth principal (logged-in core-staff browser session).
        principal = auth._decode_principal(request)
        if principal is not None and auth.principal_is_authorized(request):
            set_auth({"authorized": True, "has_principal": True,
                      "email": auth.caller_email(request, principal)})
            await self.app(scope, receive, send)
            return
        # (3) No key and no authorized principal. While the gate is on this is refused, or /mcp-auth
        #     would be an anonymous way round the gate on /mcp. A logged-in but not allow-listed
        #     principal is refused too: being able to sign in is not approval.
        if mcp_keys.gate_enabled():
            await _deny(scope, receive, send)
            return
        # Gate off (no key secret configured, or FRAN_MCP_OPEN=1): PUBLIC tier, not an error.
        set_auth({"authorized": False, "has_principal": principal is not None,
                  "email": auth.caller_email(request, principal) if principal is not None else None})
        await self.app(scope, receive, send)


app.mount("/mcp-auth", _McpAuthGate(build_mcp_auth_app()))


@app.get("/.well-known/oauth-protected-resource")
def oauth_protected_resource():
    """OAuth 2.0 Protected Resource Metadata (RFC 9728). NO LONGER USED by the auth flow: /mcp-auth is
    now gated by a per-user API key (X-FRAN-Key), not OAuth, and never returns 401, so nothing triggers
    a metadata fetch. We keep this endpoint only so it isn't actively wrong — `resource` is now the
    standards-correct server URL ({PUBLIC_ORIGIN}/mcp-auth), not the previous broken `resource=api://…`
    (the Entra App ID URI, which Claude Code rejected because it didn't equal the server URL). Public."""
    return _no_store(JSONResponse({
        "resource": f"{PUBLIC_ORIGIN}/mcp-auth",
        "authorization_servers": [
            f"https://login.microsoftonline.com/{ENTRA_TENANT_ID}/v2.0"
        ],
        "bearer_methods_supported": ["header"],
    }))


@app.exception_handler(db.GovernanceError)
async def _gov_handler(request: Request, exc: db.GovernanceError):
    # Missing credential / governance refusal -> clean 503 the UI can render.
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def _db_handler(request: Request, exc: Exception):
    # Surface DB connectivity errors (psycopg2 OperationalError etc.) as 503
    # with a readable message rather than a bare 500, so the frontend's
    # "Database unavailable" card shows the real reason.
    import psycopg2

    if isinstance(exc, psycopg2.Error):
        # The class name is enough for the "Database unavailable" card. The message can carry SQL
        # and host details, so it goes to the server log, not to the client.
        import logging
        logging.getLogger("fran.db").error("%s on %s: %s", type(exc).__name__, request.url.path,
                                           str(exc).strip()[:600])
        return JSONResponse(status_code=503,
                            content={"detail": f"Database unavailable ({type(exc).__name__})."})
    raise exc


def _json_safe(obj):
    """psycopg2 returns Decimal / datetime; make them JSON-serializable."""
    from datetime import date, datetime
    from decimal import Decimal
    from uuid import UUID

    if isinstance(obj, list):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        f = float(obj)
        return int(f) if f.is_integer() else f
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    return obj


@app.middleware("http")
async def _auth_mw(request: Request, call_next):
    """Per-request access control for the single merged deployment. Decides — once, here — whether
    THIS caller gets the confidential layer, then propagates that to the DB allowlist (db.set_internal)
    and the name-reveal (privacy.set_reveal) for the rest of the request.

    Internal iff: deployment-wide env force (db.INTERNAL_MODE) OR an authenticated, group-authorized
    SSO principal (auth.principal_is_authorized). A legacy core-facility internal key still reveals
    real names (but does NOT admit the private tables — that needs a real internal grant)."""
    from . import auth, privacy
    db.set_scope(auth.resolve_access(request))   # tier: public | lab | full (lab carries submission_ids)
    key = request.headers.get("x-internal-key") or request.query_params.get("internal_key")
    # GLOBAL name-reveal only for the unrestricted (full/core-staff) view. Lab users see SANITIZED
    # global views — their own real data is served, scoped, by /api/my — so no cross-lab leak.
    privacy.set_reveal(db.is_full() or privacy.key_ok(key))
    limited = _api_rate_check(request)
    if limited is not None:
        return limited
    return await call_next(request)


# ---------------------------------------------------------------------------
# Security response headers. A pure ASGI middleware (not @app.middleware): it only wraps `send`, so it
# never buffers a body, which keeps the streamed /mcp responses streaming, and it covers the mounted
# sub-apps, static files and the 429 the auth middleware returns. Registered AFTER _auth_mw, so it is
# the outermost layer. It changes headers only; it reads no request state.
#
# CSP sources, each tied to something the pages really load (see index.html / qc.html / app.js):
#   script-src  'unsafe-inline'  inline <script> blocks (tailwind.config, page boot) and onclick= handlers
#               cdn.tailwindcss.com (Tailwind play CDN)   cdn.jsdelivr.net (Chart.js)
#   style-src   'unsafe-inline'  the play CDN injects <style> at runtime and the pages use style=""
#               fonts.googleapis.com (Inter / JetBrains Mono stylesheet)
#   font-src    fonts.gstatic.com (the font files that stylesheet points at)
#   img-src     'self' data: blob: https:  wiki thumbnails (upload.wikimedia.org) and PI profile photos
#               (an arbitrary https host stored in the DB), so any https image
#   connect-src 'self'  every fetch() goes to this origin; export downloads are blob: URLs on an <a>
# /docs and /redoc (FastAPI defaults) load their UI from cdn.jsdelivr.net and Redoc runs a blob: worker.
# ---------------------------------------------------------------------------
_CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://cdn.jsdelivr.net",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data: blob: https:",
    "connect-src 'self'",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "frame-ancestors 'self'",
    "form-action 'self'",
])
_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"strict-transport-security", b"max-age=31536000"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
]


class _SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                have = {k.lower() for k, _ in headers}
                for k, v in _SECURITY_HEADERS:
                    if k not in have:
                        headers.append((k, v))
                ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
                if ctype.lower().startswith(b"text/html") and b"content-security-policy" not in have:
                    headers.append((b"content-security-policy", _CSP.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)


# Concurrency caps on /api/* and MCP tool calls (see app/loadguard.py). Added BEFORE the security
# headers so that layer stays outermost and its headers also go on a 429/503 from here.
from .loadguard import LoadGuard  # noqa: E402

app.add_middleware(LoadGuard)
app.add_middleware(_SecurityHeaders)


# Requests per minute to /api/* from one address with no key, and from one approved key. Core staff
# (full tier) are not limited. The anonymous figure is sized for a CLASSROOM behind one address: a
# page view fires roughly 3-15 /api calls, so 30 people clicking together stay under 600, while a
# scraper's tight loop does not. The calls every open tab makes on a timer are not counted at all.
_API_RATE_ANON = int(os.environ.get("FRAN_API_RATE", "600"))
_API_RATE_KEY = int(os.environ.get("FRAN_API_KEY_RATE", "1200"))
# Polled by every open tab (health 15 s, counts 30 s) or fired on every page load (me). Cheap, and
# counting them would let thirty idle tabs in one room use up the allowance without a single click.
_API_RATE_EXEMPT = {"/api/health", "/api/counts", "/api/me"}


def _api_rate_check(request: Request):
    """None to let the request through, or the 429 to return. Only /api/* is counted."""
    path = request.url.path
    if not path.startswith("/api/") or path in _API_RATE_EXEMPT or db.is_full():
        return None
    from . import mcp_keys, ratelimit
    who = mcp_keys.resolve_key(request.headers.get("x-fran-key"))
    if who:
        bucket, limit = f"api-key:{who[0]}", _API_RATE_KEY
    else:
        bucket, limit = f"api-ip:{ratelimit.edge_ip(request)}", _API_RATE_ANON
    if limit <= 0 or ratelimit.allow(bucket, limit=limit, window_s=60):
        return None
    return JSONResponse(
        status_code=429, headers={"Retry-After": "60"},
        content={"detail": ("Too many requests. Automated or bulk use of the FRAN API is by approval; "
                            "contact the UC Davis Proteomics Core for an access key.")})


def _bad(check, value):
    """Run a validate.* check; a rejected value is a client error (400), raised BEFORE any outside call."""
    try:
        return check(value)
    except ValueError as e:
        raise HTTPException(400, str(e))


def ok(data):
    from . import privacy
    return JSONResponse(privacy.redact(_json_safe(data), privacy.get_reveal()))


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    # inject the version into the app.js URL so every deploy busts the browser cache.
    # __INTERNAL_MODE__ / __INTERNAL_USER__ are PER-REQUEST (the auth middleware ran first), so the
    # same instance renders the confidential UI only for an authorized, logged-in caller.
    from . import auth
    tier = db.access_tier()
    user = (auth.principal_name(request) or "") if tier != "public" else ""
    html = (BASE / "templates" / "index.html").read_text() \
        .replace("__APPVER__", APP_VERSION) \
        .replace("__INTERNAL_MODE__", "true" if db.is_full() else "false") \
        .replace("__ACCESS_TIER__", tier) \
        .replace("__INTERNAL_USER__", user.replace('"', ""))
    # NEVER cache this page: its logged-in/out state is baked in per-request, so a cached copy would
    # show the wrong auth state (e.g. still "Log in" after signing in). Always revalidate with the server.
    return HTMLResponse(html, headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                       "Pragma": "no-cache", "Expires": "0"})


@app.get("/login")
def login(post: str = "/"):
    """Send the user through UC Davis SSO. Azure App Service 'Easy Auth' intercepts /.auth/* at the
    platform edge (the app never sees it) and returns here authenticated. Swap this single redirect
    target for the CAS login URL if campus IAM requires CAS instead."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(f"/.auth/login/aad?post_login_redirect_uri={post}", status_code=302)


@app.get("/logout")
def logout():
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/.auth/logout?post_logout_redirect_uri=/", status_code=302)


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.get("/qc", response_class=HTMLResponse)
def qc_page(request: Request):
    """FRAN-QC: staff-only health page (scan findings, live DB health, self-healing log). Same
    login-or-403 behaviour as /mcp-key; data comes from /api/internal/qc (also full-tier only)."""
    from . import auth
    if not db.is_full():
        msg = ('Please <a href="/login?post=/qc">log in with your UC Davis account</a> to view FRAN-QC.'
               ) if not auth._decode_principal(request) else \
              "Your account is not authorized for FRAN-QC. Contact the Proteomics Core for access."
        return _no_store(HTMLResponse(_MCP_KEY_DENIED.format(message=msg).replace(
            "<title>FRAN — MCP Key</title>", "<title>FRAN-QC</title>"), status_code=403))
    html = (BASE / "templates" / "qc.html").read_text()
    return HTMLResponse(html, headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                       "Pragma": "no-cache", "Expires": "0"})


_MCP_KEY_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>FRAN — Your Confidential MCP Key</title>
<style>
  body{{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:760px;margin:3rem auto;padding:0 1.25rem;color:#1a1a2e;line-height:1.55}}
  h1{{font-size:1.5rem}} code,pre{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}
  .key{{font-size:1.05rem;background:#0f1535;color:#7ee787;padding:.6rem .8rem;border-radius:8px;display:inline-block;word-break:break-all;user-select:all}}
  pre{{background:#0f1535;color:#e6edf3;padding:1rem;border-radius:8px;overflow-x:auto;white-space:pre-wrap;word-break:break-all}}
  .warn{{background:#fff4e5;border:1px solid #f0b429;border-radius:8px;padding:.85rem 1rem;margin:1.25rem 0}}
  .muted{{color:#666}} a{{color:#3b5bdb}}
</style></head><body>
<h1>Your FRAN confidential MCP key</h1>
<p class="muted">Signed in as <b>{email}</b> (UC Davis Proteomics Core).</p>
<p>This key lets Claude Code reach the <b>confidential</b> FRAN corpus tools (real PI / submitter /
collaborator identities and LIMS submission linkage). Your personal key:</p>
<p><span class="key">{key}</span></p>
<h2 style="font-size:1.15rem">Add it to Claude Code</h2>
<p>Run this once — it registers the FRAN MCP server with your key as a custom header:</p>
<pre>{add_cmd}</pre>
<div class="warn"><b>Keep this key secret.</b> It grants access to confidential lab data. Anyone with it
can read real PI/customer identities. Do not paste it into shared docs, tickets, or chats. If it leaks,
contact the Proteomics Core to have it rotated (rotating the server secret invalidates all keys).</div>
<p class="muted">The public, sanitized corpus needs no key — only the confidential tools do.</p>
</body></html>"""

_MCP_KEY_DENIED = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>FRAN — MCP Key</title>
<style>body{{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:640px;margin:4rem auto;padding:0 1.25rem;color:#1a1a2e;line-height:1.55}}a{{color:#3b5bdb}}</style>
</head><body><h1>Confidential MCP key</h1><p>{message}</p></body></html>"""


@app.get("/mcp-key", response_class=HTMLResponse)
def mcp_key_page(request: Request):
    """Show the logged-in, allowlisted core-staff user their personal confidential-MCP key
    (derive_key(their_email)) plus a ready-to-copy `claude mcp add …` command. Gated exactly like
    /api/internal/* — only an allowlisted EasyAuth principal sees a key; everyone else gets a short
    message. The key itself is deterministic from the email + FRAN_MCP_KEY_SECRET (no key store)."""
    from . import auth, mcp_keys
    # Not a logged-in allowlisted core-staff user → no key.
    if not auth.principal_is_authorized(request):
        msg = ('Please <a href="/login?post=/mcp-key">log in with your UC Davis account</a> to get your '
               "confidential MCP key.") if not auth._decode_principal(request) else \
              ("Your account is not authorized for the confidential FRAN MCP tools. Contact the "
               "Proteomics Core (bsphinney@ucdavis.edu) for access.")
        return _no_store(HTMLResponse(_MCP_KEY_DENIED.format(message=msg), status_code=403))
    email = auth.caller_email(request)
    if not email:
        return _no_store(HTMLResponse(_MCP_KEY_DENIED.format(
            message="Could not determine your account email from the login session."), status_code=403))
    if os.environ.get("FRAN_MCP_KEY_SECRET", "") == "":
        return _no_store(HTMLResponse(_MCP_KEY_DENIED.format(
            message="MCP keys are not configured on this deployment (FRAN_MCP_KEY_SECRET unset). "
                    "Contact the Proteomics Core."), status_code=503))
    key = mcp_keys.derive_key(email)
    add_cmd = (f'claude mcp add --transport http fran {PUBLIC_ORIGIN}/mcp-auth/ '
               f'--header "X-FRAN-Key: {key}"')
    return _no_store(HTMLResponse(_MCP_KEY_PAGE.format(email=email, key=key, add_cmd=add_cmd)))


@app.get("/api/internal/access-keys")
def api_access_keys(request: Request, email: str | None = None):
    """CORE STAFF ONLY. Lists the emails approved for programmatic access (FRAN_API_USERS). With
    ?email=, returns that person's key and the command to give them -- only if the email is already
    on the list, so approving someone is always the deliberate act of adding them to the app setting."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    from . import mcp_keys
    approved = mcp_keys._api_users()
    out: dict = {"approved": approved, "staff": mcp_keys._allowed_users(),
                 "gate_enabled": mcp_keys.gate_enabled()}
    if email:
        e = email.strip().lower()
        if e not in approved:
            raise HTTPException(404, "That email is not in FRAN_API_USERS. Add it to the app setting "
                                     "first; that is the approval.")
        if mcp_keys._secret() is None:
            raise HTTPException(503, "FRAN_MCP_KEY_SECRET is not set on this deployment.")
        k = mcp_keys.derive_key(e)
        out["key_for"] = {"email": e, "key": k,
                          "mcp_command": (f"claude mcp add --transport http fran {PUBLIC_ORIGIN}/mcp/ "
                                          f'--header "X-FRAN-Key: {k}"'),
                          "api_header": f"X-FRAN-Key: {k}"}
    return _no_store(JSONResponse(out))


@app.get("/api/me")
def api_me(request: Request):
    """LIVE login state for the frontend — fetched on every page load so the UI never shows a stale
    logged-in/out state from a cached page. Never cached. Returns only the caller's OWN identity/tier."""
    from . import auth
    tier = db.access_tier()
    return _no_store(ok({
        "authenticated": bool(request.headers.get("x-ms-client-principal")) or tier != "public",
        "tier": tier,                       # public | lab | full
        "is_full": db.is_full(),            # core staff (drives the full confidential UI)
        "name": auth.principal_name(request) if tier != "public" else None,
        "email": db.get_scope().get("email"),
        "n_submissions": len(db.scoped_submission_ids() or []) if tier == "lab" else None,
    }))


@app.get("/api/my")
def api_my(request: Request):
    """LAB (and full) users' OWN data — their CoreOmics submissions + linked FRAN searches, real
    names/paths. STRICTLY scoped to the caller's own submission_ids; returns unredacted because it's
    the caller's authorized data. Public callers get 404."""
    tier = db.access_tier()
    if tier == "public":
        raise HTTPException(404, "Not found.")
    ids = db.scoped_submission_ids()   # None for full (sees everything elsewhere); list for lab
    if tier == "full" and not ids:
        # core staff use the full directory (Collaborators); /api/my is the lab-scoped view.
        return _no_store(JSONResponse(_json_safe({"tier": "full", "n_submissions": 0, "submissions": [],
                                                  "n_searches": 0, "searches": []})))
    data = _safe(lambda: queries.my_data(ids), {"n_submissions": 0, "submissions": [],
                                                "n_searches": 0, "searches": []})
    # own data -> return UNREDACTED (bypass the global sanitizer); it's strictly the caller's submissions
    return _no_store(JSONResponse(_json_safe({"tier": tier, **data})))


@app.get("/api/export/diann_report/{search_id}")
def api_export_diann_report(search_id: str):
    """Download a DIA-NN-style report.parquet for ONE search, generated from FRAN's data, ready to
    upload to DE-LIMP (HF or local) for LIMPA. FULL staff can export any search; a LAB user only their
    OWN (search must belong to one of their submissions); public = 404. Contains real run/file names,
    so it's gated to the owner."""
    from fastapi.responses import Response
    from . import export_report
    tier = db.access_tier()
    if tier == "public":
        raise HTTPException(404, "Not found.")
    if not db.is_full():
        ids = {str(s) for s in (db.scoped_submission_ids() or [])}
        sub = _safe(lambda: queries.search_submission_id(search_id), None)
        if not sub or str(sub) not in ids:
            raise HTTPException(404, "Not found.")
    try:
        data, fname, meta = export_report.build_report_parquet(search_id)
    except export_report.ExportError as e:
        raise HTTPException(422, str(e))
    return Response(content=data, media_type="application/vnd.apache.parquet",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"',
                             "Cache-Control": "no-store",
                             "X-Report-Rows": str(meta.get("rows", 0)),
                             "X-Report-Runs": str(meta.get("runs", 0))})


@app.get("/api/export/research_brief/{search_id}")
def api_export_research_brief(search_id: str):
    """Download a markdown research brief for ONE search — a pre-filled input packet for a HIVE-connected
    Claude (the proteomics-pipeline skill) to re-search with DIA-NN + analyze with LIMPA. Same ownership
    gate as the parquet export (contains real file paths)."""
    from fastapi.responses import Response
    from . import export_report
    tier = db.access_tier()
    if tier == "public":
        raise HTTPException(404, "Not found.")
    if not db.is_full():
        ids = {str(s) for s in (db.scoped_submission_ids() or [])}
        sub = _safe(lambda: queries.search_submission_id(search_id), None)
        if not sub or str(sub) not in ids:
            raise HTTPException(404, "Not found.")
    try:
        data, fname, meta = export_report.build_research_brief(search_id)
    except export_report.ExportError as e:
        raise HTTPException(422, str(e))
    return Response(content=data, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"',
                             "Cache-Control": "no-store"})


@app.get("/api/export/resubmit_brief/{submission_id}")
def api_export_resubmit_brief(submission_id: str):
    """'Re-search this data' markdown packet for an UN-INGESTED CoreOmics submission — raw data on the
    service directory but not yet in FRAN. Pre-fills file locations (HIVE/Flinders) + full submission
    info for a HIVE-connected Claude to re-search with DIA-NN. FULL: any submission; LAB: own only; public: 404."""
    from fastapi.responses import Response
    from . import export_report
    tier = db.access_tier()
    if tier == "public":
        raise HTTPException(404, "Not found.")
    if not db.is_full():
        ids = {str(s) for s in (db.scoped_submission_ids() or [])}
        if str(submission_id) not in ids:
            raise HTTPException(404, "Not found.")
    try:
        data, fname, meta = export_report.build_resubmit_brief(submission_id)
    except export_report.ExportError as e:
        raise HTTPException(422, str(e))
    return Response(content=data, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"',
                             "Cache-Control": "no-store"})


@app.get("/api/_authcheck")
def authcheck(request: Request):
    """Diagnostic (safe — reports only the CALLER's own identity + booleans, no other data)."""
    from . import auth
    principal = auth._decode_principal(request)
    return _no_store(ok({
        "has_principal_header": bool(request.headers.get("x-ms-client-principal")),
        "principal_name_header": request.headers.get("x-ms-client-principal-name"),
        "decoded_name": auth.principal_name(request),
        "principal_decoded": principal is not None,
        "tier": db.access_tier(),
        "is_full": db.is_full(),
        "is_internal": db.is_internal(),
        "n_scoped_submissions": len(db.scoped_submission_ids() or []),
        # COUNT only — never the roster: this endpoint is unauthenticated, and the per-user MCP key is
        # HMAC(secret, email), so exposing the allowlisted emails hands an attacker the exact identities
        # to forge keys for. (bug-sec #2)
        "n_allowed_users_configured": len(auth.ALLOWED_USERS),
        "group_configured": bool(auth.REQUIRED_GROUP),
    }))


@app.get("/health")
@app.get("/api/health")  # /api/health alias: the custom-domain edge layer hijacks the bare /health
                         # path (returns its own "OK"), so the frontend reads status from /api/health.
def health():
    h = db.healthcheck()
    if isinstance(h, dict):
        h = {**h, "version": APP_VERSION}
    return ok(h)


@app.get("/version")
def version():
    """App version plus the pipeline versions recorded in the corpus.

    The app is read-only and cannot stamp itself, so the ingest side records into
    `delimp_component_version` and this reads back the latest row per component. That makes one URL
    answer "which code produced what I'm looking at" — the question that was unanswerable while the
    ingestor, the XIC extractor and the app each kept a version constant that reached nothing."""
    out = {"version": APP_VERSION, "app": APP_VERSION}
    # The one field that can prove WHICH build answered. Omitted rather than null when running
    # from a source tree, so "field absent" and "wrong sha" are distinguishable to the deploy gate.
    if BUILD_SHA:
        out["build_sha"] = BUILD_SHA
    try:
        rows = queries.component_versions()
        if rows:
            out["pipeline"] = {r["component"]: {"version": r["version"],
                                                "recorded_at": r["recorded_at"],
                                                "git_sha": r.get("git_sha")}
                               for r in rows}
    except Exception:
        # Never let version reporting take down the endpoint that reports health.
        out["pipeline"] = None
    return ok(out)


# ---------------------------------------------------------------------------
# API — overview / dashboard
# ---------------------------------------------------------------------------
def _safe(producer, fallback):
    """Run a dashboard section; on any DB error (e.g. a slow GROUP BY hitting the
    statement timeout) return a fallback so one slow section never blanks or 503s
    the whole overview. The counts already degrade per-card inside the producer."""
    try:
        return producer()
    except Exception:  # noqa: BLE001
        return fallback


@app.get("/api/overview")
def api_overview():
    return ok(
        {
            "counts": _safe(queries.overview_counts, {}),
            "species": _safe(queries.species_distribution, []),
            "platforms": _safe(queries.platform_distribution, []),
            "engines": _safe(queries.engine_distribution, []),
            "charges": _safe(queries.charge_distribution, []),
            "recent_searches": _safe(lambda: queries.recent_searches(8), []),
        }
    )


@app.get("/api/leaderboards")
def api_leaderboards(limit: int = 40):
    """Corpus 'most common' leaderboards — heavy GROUP BYs, long-cached, each
    degrades to [] independently if its query times out."""
    lim = max(5, min(int(limit), 100))
    return ok({
        "peptides": _safe(lambda: queries.top_peptides(lim), []),
        "proteins": _safe(lambda: queries.top_proteins(lim), []),
        "genes": _safe(lambda: queries.top_genes(lim), []),
    })


@app.get("/api/proteins_showcase")
def api_proteins_showcase():
    """Proteins Showcase — fun, data-grounded tour: conservation hall of fame, biology-only
    conservation, whimsically-named gallery, function breakdown, contaminant gallery, superlatives."""
    return ok({"showcase": _safe(queries.proteins_showcase, {})})


@app.get("/api/species_showcase")
def api_species_showcase():
    """Species Showcase — cross-species fun facts: most-sampled species, the rarest
    'seen once' club, species with the most protein groups identified, a heuristic
    taxonomic-breadth breakdown, and a spotlight species. All from real corpus data
    over cheap indexed sources (run counts + delimp_mv_species_proteins)."""
    return ok({"showcase": _safe(queries.species_showcase, {})})


# FULL (core staff) ONLY — the cross-lab directory. Lab users are NOT admitted here (they'd see other
# labs' people); their own data is served, scoped, by /api/my. Hence is_full(), not is_internal().
@app.get("/api/internal/qc")
def api_internal_qc():
    """FULL only: FRAN-QC scan history + events + live DB health."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    from . import qc
    return ok({"overview": _safe(qc.qc_overview, {"latest": None, "history": [], "events": [],
                                                  "growth": {}, "note": "unavailable"}),
               "db_health": _safe(qc.db_health, {"unavailable": {"db_health": "failed"}})})


@app.get("/api/internal/collaborators")
def api_internal_collaborators():
    """FULL only: the collaborator directory from provenance."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    return ok(_safe(queries.internal_collaborators, {"collaborators": []}))


@app.get("/api/internal/collaborator/{name:path}")
def api_internal_collaborator(name: str):
    """FULL only: all searches for one collaborator, real names + paths."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    return ok(_safe(lambda: queries.internal_collaborator_searches(name), {"client": name, "searches": []}))


@app.get("/api/internal/labs")
def api_internal_labs():
    """FULL only: real PI labs from CoreOmics, grouped by institution."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    return ok(_safe(queries.internal_labs_by_institution, {"institutions": []}))


@app.get("/api/internal/people_search")
def api_internal_people_search(q: str, limit: int = 80):
    """FULL only: find searches by PI / submitter / submission number / institute."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    return ok(_safe(lambda: queries.internal_people_search(q, limit), {"q": q, "total": 0, "rows": []}))


@app.get("/api/internal/submission/{submission_id}")
def api_internal_submission(submission_id: str):
    """One CoreOmics submission + all FRAN searches under it. FULL sees any; a LAB user only their OWN
    submission (else 404 — never another lab's submission)."""
    if not db.is_internal():
        raise HTTPException(404, "Not found.")
    if not db.is_full():
        ids = db.scoped_submission_ids() or []
        if str(submission_id) not in {str(s) for s in ids}:
            raise HTTPException(404, "Not found.")
    return ok(_safe(lambda: queries.internal_submission(submission_id),
                    {"submission_id": submission_id, "submission": None, "searches": []}))


@app.get("/api/internal/submissions")
def api_internal_submissions(q: str = "", limit: int = 100, offset: int = 0):
    """FULL only: the submission directory — every numbered CoreOmics submission, newest first."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    return ok(_safe(lambda: queries.internal_submissions(q or None, limit, offset),
                    {"submissions": [], "total": 0}))


@app.get("/api/internal/lab/{pi:path}")
def api_internal_lab(pi: str):
    """FULL only: a lab/PI page — all submissions + searches for a PI."""
    if not db.is_full():
        raise HTTPException(404, "Not found.")
    return ok(_safe(lambda: queries.internal_lab(pi), {"pi": pi, "submissions": [], "searches": []}))


@app.get("/api/weekly_poem")
def api_weekly_poem():
    """A 'Found Poem of the Week' built from the words hidden in the corpus peptides — rotates weekly."""
    return ok({"poem": _safe(queries.weekly_poem, None)})


@app.get("/api/proteome_code")
def api_proteome_code():
    """THE PROTEOME CODE 🔮 — hidden phrases + protein prophecies found in the peptides."""
    return ok(_safe(queries.proteome_code, {"available": False, "phrases": [], "prophecies": []}))


@app.get("/api/wordhunt")
def api_wordhunt():
    """Fun: English words / names / spicy words hidden in the corpus peptides."""
    return ok({"words": _safe(queries.word_leaderboard, [])})


@app.get("/api/peptides_showcase")
def api_peptides_showcase():
    """Fun, fact-filled tour of the corpus' peptides: hero stats, physico-chemical
    & composition superlatives (longest/heaviest/most-Cys/most-hydrophobic/...),
    palindromes, flyability extremes + the 4-class breakdown, and the hidden-words
    hunt. All computed over bounded precomputed matviews (never a live precursor
    GROUP BY), so it's fast and never trips the 30s timeout."""
    return ok(_safe(queries.peptides_showcase, {"available": False, "pool_size": 0}))


@app.get("/api/corpus_facts")
def api_corpus_facts():
    """Self-description numbers for the landing page (lane size, engines, date span). Live, so the
    intro panel cannot quote a figure that stopped being true after the next ingest."""
    return ok(_safe(queries.corpus_facts, {}))


@app.get("/api/counts")
def api_counts():
    """Cheap counts only — for the live auto-refresh ticker."""
    return ok(queries.overview_counts())


@app.get("/api/im_density")
def api_im_density(
    search_id: str | None = None,
    n: int = Query(6000, ge=500, le=20000),
):
    return ok(queries.im_rt_density_sample(search_id, n))  # {points, x_axis}


@app.get("/api/flyability_scatter")
def api_flyability_scatter(n: int = Query(8000, ge=500, le=30000)):
    """Predicted peptide flyability (Koina PFly) vs observed mean log2 intensity, one point
    per peptide — the Highlights 'flyability vs intensity' plot."""
    return ok({"points": _safe(lambda: queries.flyability_scatter(n), [])})


@app.get("/api/flyability_summary")
def api_flyability_summary():
    """Corpus-wide flyability category breakdown — % of peptides in each of PFly's four
    most-likely classes (strong / intermediate / weak / non-flyer)."""
    return ok(_safe(lambda: queries.flyability_summary(), {"total": 0, "categories": []}))


# ---------------------------------------------------------------------------
# API — search
# ---------------------------------------------------------------------------
@app.get("/api/search/peptides")
def api_search_peptides(
    q: str,
    exact: bool = False,
    limit: int = 50,
    offset: int = 0,
):
    if len(q.strip()) < 2:
        raise HTTPException(400, "Query must be at least 2 characters.")
    return ok(queries.search_peptides(q, exact, limit, offset))


@app.get("/api/search/proteins")
def api_search_proteins(q: str, limit: int = 50, offset: int = 0):
    if len(q.strip()) < 2:
        raise HTTPException(400, "Query must be at least 2 characters.")
    return ok(queries.search_proteins(q, limit, offset))


@app.get("/api/search/species")
def api_search_species(q: str, limit: int = 60):
    """Search identified species by scientific OR common name (e.g. 'dog', 'yeast', 'bat')."""
    if len(q.strip()) < 2:
        raise HTTPException(400, "Query must be at least 2 characters.")
    return ok(queries.search_species(q, limit))


# ---------------------------------------------------------------------------
# API — detail
# ---------------------------------------------------------------------------
@app.get("/api/protein/{protein_group:path}/summary")
def api_protein_summary(protein_group: str):
    """Rich human-readable protein summary (function/location/interactions/links/trivia)."""
    from . import annotation
    _bad(validate.protein_group, protein_group)
    acc = protein_group.split(";")[0].strip()
    return ok({"summary": annotation.protein_summary(acc)})


@app.get("/api/protein/{protein_group:path}/card")
def api_protein_card(protein_group: str):
    """Fun 'trading card' stats for the protein pane: cross-species conservation, abundance
    percentile vs the corpus, peak run/organism, detection breadth, best confidence, contaminant
    flair, + Wikipedia blurb/image and UniProt/AlphaFold links. Before the catch-all so /card isn't eaten."""
    import re as _re
    from . import annotation
    _bad(validate.protein_group, protein_group)
    stats = queries.protein_card_stats(protein_group)
    # strip contaminant prefixes (cRAP-/Cont_) so UniProt/AlphaFold links resolve, not 404
    acc = annotation.clean_accession(protein_group.split(";")[0].strip())
    gene = (stats or {}).get("gene") or ""
    clean_gene = _re.sub(r"^(crap-|cont[_-])", "", gene, flags=_re.I).strip() or None
    # The trivia blurb used the bare GENE SYMBOL — for short/ambiguous symbols that hits unrelated
    # pages (gene "spa" -> the wellness "Spa", not Staph Protein A). So: prefer the protein NAME,
    # and ACCEPT a blurb only if it reads as biology (else drop it rather than show nonsense).
    _BIO = ("protein", "gene", "enzyme", "peptide", "amino acid", "receptor", "kinase", "antibody",
            "immunoglobulin", "chromosome", "encoded", "expressed", "cellular", "membrane",
            "molecular", "domain", "residue", "proteome", "genome", "bacteri", "virus", "hormone",
            "signaling", "signalling", "metaboli", "transcription", "ribosom", "mitochond", "secreted")
    def _bio_ok(w):
        # only show trivia if the blurb reads as biology — drops "spa"->wellness, "ALB"->Albania,
        # etc. We deliberately do NOT fall back to the protein NAME: that finds plausible-but-WRONG
        # pages (gene 'spa'/Protein A matched human IGBP1). Better to show no trivia than wrong trivia.
        return bool(w) and any(t in ((w.get("extract") or "") + " " + (w.get("title") or "")).lower() for t in _BIO)
    wiki = None
    for title in (clean_gene, gene or None):
        if title and title not in ("NaN", "nan"):
            w = _safe(lambda t=title: annotation.fetch_wikipedia(t), None)
            if _bio_ok(w):
                wiki = w
                break
    links = {"uniprot": f"https://www.uniprot.org/uniprotkb/{acc}",
             "alphafold": f"https://alphafold.ebi.ac.uk/entry/{acc}"}
    return ok({"accession": acc, "card": stats, "wikipedia": wiki, "links": links})


@app.get("/api/protein/{protein_group:path}/coverage")
def api_protein_coverage(protein_group: str, search_id: str | None = None):
    """Sequence coverage map: UniProt sequence + observed corpus peptides mapped
    onto it. Registered before the catch-all so the /coverage suffix isn't eaten.
    With search_id, each peptide carries "here" — whether that search saw it. A malformed search_id
    is a client error (400) — it is NOT silently dropped to an unscoped response, which would hand
    the caller a different shape than it asked for (the same class of bug the scoped cache key
    exists to prevent)."""
    from . import coverage as cov
    _bad(validate.protein_group, protein_group)
    if search_id is not None:
        try:
            uuid.UUID(search_id)
        except ValueError:
            raise HTTPException(400, "search_id must be a valid UUID.")
    data = queries.protein_coverage_peptides(protein_group, search_id=search_id)
    acc = protein_group.split(";")[0].strip()
    custom = queries.is_custom_accession(protein_group, data.get("gene"))
    seq = "" if custom else cov.fetch_uniprot_sequence(acc)
    mapped = cov.map_coverage(seq, data.get("peptides") or [])
    resp = {"accession": acc, "protein_group": protein_group, "gene": data.get("gene"),
            "custom_construct": custom,
            "sequence": seq, "sequence_available": bool(seq), **mapped,
            "sites": data.get("sites") or []}
    if data.get("scan_failed"):
        resp["scan_failed"] = True          # timeout, NOT "no peptides": the UI must say so
    if data.get("corpus_unavailable"):
        resp["corpus_unavailable"] = True   # only this search's peptides; corpus comparison missing
    if data.get("scope_unavailable"):
        # The "here" lookup itself failed (see protein_coverage_peptides): peptides carry no "here"
        # key at all here, so the UI must say "comparison unavailable" rather than infer "not found".
        resp["scope_unavailable"] = True
    if data.get("sites_unavailable"):
        # The sites aggregate itself failed (fix round 1, MAJOR #5): `sites` is [], but that must
        # not be read as "no modifications" -- the UI renders "modification data unavailable"
        # instead of a silent, clean-looking unmodified protein.
        resp["sites_unavailable"] = True
    return ok(resp)


@app.get("/api/protein/{protein_group:path}")
def api_protein(protein_group: str):
    from . import coverage as cov

    _bad(validate.protein_group, protein_group)
    res = queries.protein_detail(protein_group)
    if not res["summary"]:
        raise HTTPException(404, "Protein group not found.")
    # Observed peptides are computed ONCE here (protein_detail no longer does it) via the
    # bounded+timed coverage query. The corpus has no explicit peptide->protein link, so this
    # candidate list is everything co-observed in runs where this PG was reported -- which
    # wrongly includes co-eluting OTHER proteins' peptides (the KNG1-shows-FGG bug, and the
    # inflated "31k unique peptides"). When we have the canonical UniProt/NCBI sequence we make
    # it the source of truth: keep only peptides that actually map onto it (I/L-equated
    # substring), exactly the set the coverage map draws. Else fall back to co-observed (flagged).
    acc = protein_group.split(";")[0].strip()
    cand = queries.protein_coverage_peptides(protein_group).get("peptides") or []
    # Custom-FASTA placeholder (recombinant construct, e.g. P0000 / gene 'whoKnows') -> no public
    # entry exists, so don't bother fetching a sequence; flag it so the UI shows a friendly note
    # instead of a "sequence not available" error + dead UniProt link.
    res["custom_construct"] = queries.is_custom_accession(protein_group, (res["summary"] or {}).get("gene"))
    seq = "" if res["custom_construct"] else cov.fetch_uniprot_sequence(acc)
    if seq:
        mapped = cov.map_coverage(seq, cand)
        res["peptides"] = sorted(mapped["peptides"], key=lambda p: p.get("n_precursors") or 0, reverse=True)
        res["n_mapped_peptides"] = mapped["n_mapped"]
        res["coverage_pct"] = mapped["coverage_pct"]
        res["peptides_sequence_mapped"] = True
    else:
        # No canonical sequence (custom construct / unknown accession / UniProt+NCBI down) -> we
        # cannot verify membership; fall back to co-observed, flagged so the UI says so.
        res["peptides"] = cand
        res["peptides_sequence_mapped"] = False
        res["n_mapped_peptides"] = None
    return ok(res)


@app.get("/api/peptide/{stripped_seq}/lca")
def api_peptide_lca(stripped_seq: str):
    """Taxonomic LCA of the peptide across UniProt (Unipept pept2lca)."""
    from . import lca as lca_mod
    _bad(validate.peptide, stripped_seq)
    return ok({"lca": lca_mod.peptide_lca(stripped_seq)})


@app.get("/api/peptide/{stripped_seq}/proteins")
def api_peptide_proteins(stripped_seq: str):
    """All UniProt proteins containing this peptide across all taxa (homologues),
    grouped by organism — Unipept pept2prot."""
    from . import lca as lca_mod
    _bad(validate.peptide, stripped_seq)
    return ok({"proteins": lca_mod.peptide_proteins(stripped_seq)})


@app.get("/api/gene/{gene}/summary")
def api_gene_summary(gene: str):
    """Plain-language gene identity + biologist resource links (UniProt/GeneCards/HPA/GTEx...)."""
    from . import annotation
    _bad(validate.gene, gene)
    return ok({"summary": annotation.gene_summary(gene)})


@app.get("/api/gene/{gene}")
def api_gene(gene: str):
    """All corpus proteins for a gene + where it's seen + which pipelines found it."""
    res = queries.gene_detail(gene)
    if not res["proteins"]:
        raise HTTPException(404, "Gene not found in corpus.")
    return ok(res)


@app.get("/api/tissue/{tissue:path}/runs")
def api_tissue_runs(tissue: str, limit: int = 60):
    """Acquisitions inferred to be this tissue. INFERRED, not curated — see /api/species/{n}/tissues."""
    return ok(_safe(lambda: queries.tissue_runs(tissue, limit), {"tissue": tissue, "rows": []}))


@app.get("/api/species/{name:path}/tissues")
def api_species_tissues(name: str, limit: int = 40):
    """Inferred tissue breakdown for a species (human only — the reference atlas is human)."""
    return ok(_safe(lambda: queries.species_tissues(name, limit), {"available": False}))


@app.get("/api/species/{name:path}")
def api_species(name: str):
    """Species detail 'trading card': protein cool-stats (counts, most/least abundant, function
    breakdown, whimsical protein) for one organism."""
    res = _safe(lambda: queries.species_detail(name), {"organism": name, "n_proteins": 0})
    if not res or not res.get("n_proteins"):
        raise HTTPException(404, "Species not found in corpus.")
    return ok(res)


# ── cross-engine comparison ──────────────────────────────────────────────────────────────────────
# Two engines over the SAME raw file is the only fair comparison: sample, instrument and gradient
# are held constant, so the software is the only variable left. These endpoints exist because the
# comparison is easy to get wrong -- see the traps documented above queries.multi_engine_runs().


@app.get("/api/engines/runs")
def api_engine_runs(limit: int = Query(200, ge=1, le=500)):
    """Acquisitions searched by 2+ engines — the list the comparison page opens on."""
    return ok({"rows": _safe(lambda: queries.multi_engine_runs(limit), []),
               "totals": _safe(queries.multi_engine_totals, {})})


@app.get("/api/engines/species")
def api_engine_species(limit: int = Query(60, ge=1, le=200)):
    """The same coverage grouped by organism, so you can ask 'what do we have cross-engine
    evidence for in mouse?' rather than hunting through run names."""
    return ok({"rows": _safe(lambda: queries.engine_species_summary(limit), [])})


@app.get("/api/engines/run/{raw_basename}")
def api_engine_run(raw_basename: str, a: str = Query(""), b: str = Query("")):
    """Full two-engine comparison for one acquisition."""
    res = _safe(lambda: queries.engine_comparison(raw_basename, a, b), {})
    if not res or res.get("error"):
        raise HTTPException(404, (res or {}).get("error") or "No multi-engine comparison for that run.")
    return ok(res)


@app.get("/api/engines/run/{raw_basename}/all")
def api_engines_run_all(raw_basename: str):
    """Every engine that searched this acquisition, in one view (no pair to pick)."""
    return ok(_safe(lambda: queries.engine_comparison_all(raw_basename), {}))


@app.get("/api/engines/run/{raw_basename}/xic")
def api_engines_run_xic(raw_basename: str, per_class: int = Query(8, ge=1, le=24)):
    """Example chromatograms for this acquisition, split into peptides every engine found and
    peptides only one engine found."""
    return ok(_safe(lambda: queries.engine_run_xic(raw_basename, per_class), {}))


@app.get("/api/engines/run/{raw_basename}/combo")
def api_engines_run_combo(raw_basename: str, engines: str = Query(""),
                          limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    """The precursors found by EXACTLY this set of engines — what an UpSet bar represents."""
    return ok(_safe(lambda: queries.engine_combo_peptides(raw_basename, engines, limit, offset),
                    {"rows": [], "total": 0}))


@app.get("/api/engines/run/{raw_basename}/peptides")
def api_engine_peptides(raw_basename: str, a: str = Query(""), b: str = Query(""),
                        mode: str = Query("only_a"), limit: int = Query(50, ge=1, le=200),
                        offset: int = Query(0, ge=0)):
    """The peptides behind the counts: unique to either engine, charge-state disagreements, or
    I/L spelling differences."""
    if mode not in ("only_a", "only_b", "shared", "charge", "il"):
        raise HTTPException(400, "mode must be one of only_a, only_b, shared, charge, il")
    return ok(_safe(lambda: queries.engine_disagreement_peptides(raw_basename, a, b, mode, limit,
                                                                 offset),
                    {"rows": [], "total": 0}))


@app.get("/api/wiki")
def api_wiki(title: str = Query(...)):
    """Cached Wikipedia summary (extract + image + url) for fun facts — used by the species page
    (pass common or scientific name). Returns {wiki: null} when there's no clean page."""
    from . import annotation
    _bad(validate.wiki_title, title)
    return ok({"wiki": _safe(lambda: annotation.fetch_wikipedia(title), None)})


@app.get("/api/peptide/{stripped_seq}/fragments")
def api_peptide_fragments(stripped_seq: str, carbamidomethyl: bool = True, max_charge: int = 2):
    """Theoretical b/y fragment ions (computed from sequence). Layer-1 of the spectrum view."""
    from . import fragments as frag
    return ok({"fragments": frag.fragments(stripped_seq, carbamidomethyl, max(1, min(max_charge, 3)))})


@app.get("/api/peptide/{stripped_seq}/observed")
def api_peptide_observed(request: Request, stripped_seq: str, charge: int | None = None):
    """Layer-0: the REAL measured MS2 spectrum for this peptide, read on demand from the
    observed-spectrum blob (identity-decoupled). Rate-limited per client; one peptide per request,
    no bulk path — so the corpus can't be scraped out through it."""
    from . import ratelimit, observed_spectrum as obs
    ip = ratelimit.client_ip(request)
    if not ratelimit.allow(f"observed:{ip}", limit=30, window_s=60):
        raise HTTPException(429, "Too many spectrum requests — please slow down.")
    z = max(1, min(charge, 6)) if charge else None
    return ok({"observed": _safe(lambda: obs.observed_spectrum(stripped_seq, z), None)})


@app.get("/api/peptide/{stripped_seq}/charges")
def api_peptide_charges(stripped_seq: str):
    """Per-charge abundance for this peptide — detection frequency AND intensity share, so
    "is the +2 seen more than the +3?" can be answered both ways."""
    return ok({"charges": _safe(lambda: queries.peptide_charge_distribution(stripped_seq),
                                {"charges": [], "n_obs": 0})})


@app.get("/api/peptide/{stripped_seq}/predicted")
def api_peptide_predicted(stripped_seq: str, charge: int = 2, ce: float = 28.0):
    """Koina model-predicted fragment intensities (Prosit/AlphaPeptDeep/ms2pip) + the
    across-model average — to compare independent predictors with the search library."""
    from . import koina
    _bad(validate.peptide, stripped_seq)
    _bad(validate.collision_energy, ce)
    z = max(1, min(charge, 6))
    return ok({"predicted": koina.predict(stripped_seq, z, ce=ce),
               "search_library": queries.peptide_search_library(stripped_seq, z)})


@app.get("/api/peptide/{stripped_seq}/xic")
def api_peptide_xic(request: Request, stripped_seq: str):
    """Dual-pane XIC (MS1 + top-6 common quant fragments) with per-fragment usage %.
    Curated rows (delimp_precursor_xic, apex-aligned averages) first; when the peptide has none,
    one measured run from its XIC lane in blob storage (observed_xic, labelled single_run).
    Only the blob fallback is rate-limited -- the curated path is a plain indexed lookup."""
    x = queries.peptide_xic(stripped_seq)
    if not (x or {}).get("available"):
        from . import ratelimit, observed_xic
        if ratelimit.allow(f"xic:{ratelimit.client_ip(request)}", limit=30, window_s=60):
            x = _safe(lambda: observed_xic.lane_xic(stripped_seq), x) or x
    return ok({"xic": x})


@app.get("/api/peptide/{stripped_seq}/interference")
def api_peptide_interference(stripped_seq: str):
    """Shared-transition / interference: other peptides sharing this one's quant fragment
    m/z, flagged co-eluting (interference) vs RT-resolved."""
    return ok({"interference": queries.peptide_interference(stripped_seq)})


@app.get("/api/peptide/{stripped_seq}/summary")
def api_peptide_summary(stripped_seq: str):
    """Plain-language identity/function of the peptide's protein(s)."""
    from . import annotation
    _bad(validate.peptide, stripped_seq)
    return ok({"summary": annotation.peptide_summary(stripped_seq)})


@app.get("/api/peptide/{stripped_seq}/flyability")
def api_peptide_flyability(stripped_seq: str):
    """Predicted flyability (Koina PFly, pfly_2024_fine_tuned). Uses the precomputed corpus
    table when present, else scores this one peptide live. 0 = poor flyer, 1 = strong flyer;
    classes = the 4-class softmax (class 1 poor .. class 4 strong)."""
    _bad(validate.peptide, stripped_seq)
    rec = queries.peptide_flyability(stripped_seq)
    if rec and rec.get("flyability") is not None:
        return ok({"flyability": rec["flyability"],
                   "classes": [rec.get("c1"), rec.get("c2"), rec.get("c3"), rec.get("c4")],
                   "n_obs": rec.get("n_obs"), "mean_log2_intensity": rec.get("mean_log2_intensity"),
                   "model": rec.get("model"), "source": "precomputed"})
    from . import koina
    seq = (stripped_seq or "").strip().upper()
    live = koina.predict_flyability([seq]).get(seq) if seq.isalpha() else None
    if not live:
        return ok({"flyability": None})
    return ok({"flyability": live["score"], "classes": live["classes"],
               "model": koina._PFLY_MODEL, "source": "live"})


@app.get("/api/peptide/{stripped_seq}/funfacts")
def api_peptide_funfacts(stripped_seq: str):
    """Peptide 'trading card': sequence-intrinsic physico-chem (computed) + live corpus stats —
    cross-species breadth, observation/charge/engine breadth, ion mobility & RT/iRT, peak abundance."""
    return ok({"funfacts": _safe(lambda: queries.peptide_fun_facts(stripped_seq), {"found": False})})


@app.get("/api/peptide/{stripped_seq}")
def api_peptide(stripped_seq: str):
    res = queries.peptide_detail(stripped_seq)
    if not res["summary"]:
        raise HTTPException(404, "Peptide not found.")
    return ok(res)


@app.get("/api/searches")
def api_searches(limit: int = 50, offset: int = 0):
    return ok(queries.list_searches(limit, offset))


@app.get("/api/search/{search_id}")
def api_search_detail(search_id: str):
    res = queries.search_detail(search_id)
    if not res["summary"]:
        raise HTTPException(404, "Search not found.")
    return ok(res)


@app.get("/api/search/{search_id}/matrix")
def api_search_matrix(search_id: str, mode: str = "cv", limit: int = 50, filters: str = ""):
    """The protein x sample matrix for a search page's heatmap.

    Public-tier: every table it reads is in PUBLIC_TABLES. `mode` is validated inside
    search_protein_matrix() against a fixed dict and falls back to "cv", so an unknown value can
    never reach SQL.

    `filters` is a comma-separated subset of _MATRIX_FILTERS, passed through UNTOUCHED and
    UNINTERPOLATED. It is normalized inside search_protein_matrix() — dropped to the known tokens
    before it reaches either the SQL or the cache key — so a second validation here would only be
    a second place to get it wrong. What this route must NOT do is build any string from it.

    A malformed search_id is a client error (400), the same guard api_protein_coverage above
    applies. Without it psycopg2 raises InvalidTextRepresentation deep in the query and the
    generic handler turns it into a 503 whose detail carries a fragment of the server's SQL with
    the caller's own input echoed back — which the frontend then renders to an anonymous visitor
    as "Database unavailable", a false outage for a typo.
    """
    try:
        uuid.UUID(search_id)
    except ValueError:
        raise HTTPException(400, "search_id must be a valid UUID.")
    return ok(queries.search_protein_matrix(search_id, mode=mode,
                                           limit=max(1, min(int(limit), 200)), filters=filters))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "7860")),
        reload=False,
    )
