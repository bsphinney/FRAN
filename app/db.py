"""
Secure, read-only PostgreSQL access layer for the DE-LIMP corpus browser.

GOVERNANCE (non-negotiable, enforced here):
  1. READ-ONLY. The connection is opened with a read-only session
     (default_transaction_read_only) so the server is structurally unable to
     issue INSERT/UPDATE/DELETE/DDL even if a future bug tried to.
  2. PUBLIC-LAYER-ONLY HARD ALLOWLIST. Every table named in a query is checked
     against PUBLIC_TABLES. The internal/customer tables
     (delimp_searches_internal, delimp_raw_files_internal) are NOT in the
     allowlist, so they cannot be queried through this layer.
  3. PARAMETERIZED QUERIES ONLY. All callers pass psycopg2 params; there is no
     path that interpolates user input into SQL text.
  4. CREDENTIALS VIA ENV. The DB password comes from $DELIMP_PG_PASSWORD or a
     token file at $DELIMP_PG_TOKEN_FILE. Never committed.
"""

from __future__ import annotations

import contextvars
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable, Sequence

import psycopg2
import psycopg2.extras
import psycopg2.pool

# ---------------------------------------------------------------------------
# Hard allowlist — the ONLY tables this app may ever read.
# Internal/customer tables are deliberately absent.
# ---------------------------------------------------------------------------
PUBLIC_TABLES: frozenset[str] = frozenset(
    {
        "delimp_searches",
        "raw_files",
        "search_raw_files",
        "delimp_sample_metadata",
        "delimp_proteins",
        "delimp_precursors",
        "delimp_consensus_ids",
        "delimp_schema_version",
        "delimp_precursor_xic",
        "delimp_xic_quant",
        "delimp_search_sources",
        # observed-spectrum Lance registry: maps search_id -> blob dataset path + row/fragment counts.
        # No customer data (just paths/counts/md5); used to locate a peptide's measured spectrum in
        # the franfragments blob for the /api/peptide/{seq}/observed layer.
        "delimp_spectrum_lane",
        # XIC Lance registry: search_id -> lane dataset path + counts (no customer data). Locates a
        # peptide's measured chromatogram in franfragments/xic for the /xic fallback (observed_xic).
        "delimp_xic_lane",
        # engine-comparison results computed ahead by ingest/precompute_engine_comparisons.py.
        # Holds only what the comparison page already shows; run and search names in it are
        # redacted on the way out like every other response.
        "delimp_engine_comparison",
        # precomputed leaderboard snapshots (Highlights) — full GROUP BY over millions of
        # precursor rows times out live on PG Farm, so these are refreshed offline.
        "delimp_mv_top_peptides",
        "delimp_mv_top_proteins",
        "delimp_mv_top_genes",
        "delimp_mv_im_scatter",
        # exact distinct peptide / protein-group counts for the header (planner n_distinct
        # estimate is 8x low on high-cardinality columns) — refreshed offline
        "delimp_mv_corpus_stats",
        # per-species protein aggregation for the species detail page (avoids a live GROUP BY)
        "delimp_mv_species_proteins",
        # per-protein-group rollup (precomputed) — powers the proteins showcase via top-N slices
        # instead of a live 499k-row aggregate. Refreshed offline.
        "delimp_mv_protein_agg",
        # per-species reference proteome sizes (NCBI protein-coding genes + UniProt reviewed/isoforms)
        # — the denominator for the "% of proteome identified" stat. Public reference data.
        "delimp_proteome_reference",
        # precomputed Koina PFly flyability per peptide (peptide page + Highlights scatter)
        "delimp_peptide_flyability",
        # one row per DISTINCT peptide (I/L-normalised, pg_trgm GIN) -- serves substring peptide search
        # in ms instead of a scan of the 763M-row precursors table. Built offline (see
        # ingest/migrations/2026-11-16_peptide_trgm_index.sql). Sequences + counts only.
        "delimp_peptide_index",
        # precomputed hidden-words leaderboard over ALL distinct peptides (Highlights word hunt) —
        # scanning ~2M peptides live is too slow, so it's computed offline by scripts/wordhunt_all.py
        "delimp_word_leaderboard",
        # precomputed peptides-showcase superlatives over ALL peptides seen >=2x + the long-tail
        # detection-frequency histogram — built offline by scripts/peptides_survey_all.py
        "delimp_peptide_superlatives_snapshot",
        # THE PROTEOME CODE 🔮 — hidden phrases/prophecies found in peptides (scripts/proteome_code.py)
        "delimp_proteome_code",
        # which pipeline code produced the corpus (ingest/versions.py writes it; /version reads it).
        # Versions, git shas and hostnames only — no customer data.
        "delimp_component_version",
        # delimp_precursor_xic.fragments flattened to one row per fragment with a btree on mz, so the
        # shared-transition panel is an index range scan instead of a 264k-row jsonb explosion.
        "delimp_xic_fragment",
        # exact COUNT(DISTINCT stripped_seq) per protein_group, precomputed offline. Live, this
        # costs 3.5s for ALB but 27.4s for KRT1 (heap locality, not row count), so it timed out and
        # the gene page rendered "—" for every protein group. Built by
        # ingest/build_protein_peptide_counts.py; top up after each ingest.
        "delimp_protein_peptide_count",
        # INFERRED sample tissue per human acquisition (marker enrichment vs the Yue et al. 2026
        # atlas) and blood-matrix calls. Predicted only — never curated, never asserted onto
        # delimp_sample_metadata, whose ontology columns remain 0% populated.
        "delimp_tissue_prediction",
        "delimp_tissue_marker_panel",
        # HGNC approved/alias/previous symbols -> approved protein-coding gene. Makes
        # "% of proteome identified" a real intersection instead of observed-symbols/count.
        "delimp_gene_reference",
        # per-gene corpus-wide reach (n_searches/n_samples) + mean percent_rank(), keyed on
        # upper(gene) — powers the search-detail heatmap's "how rare is this protein across the
        # whole corpus" cell. Precomputed offline: the live scan is 121-637s depending on key,
        # the percentile 97s. Built by ingest/migrations/2026-09-09_protein_corpus_reach.sql +
        # its populator; refreshed offline like the delimp_mv_* snapshots above.
        "delimp_protein_corpus_reach",
        # per-(protein_group, peptide) counts, precomputed: the live GROUP BY behind the protein
        # page's peptide list takes 79 s for albumin against a 25 s cap. Rebuilt offline by
        # ingest/refresh_protein_peptides.py (build beside, then swap). No customer data.
        "delimp_protein_peptides",
        # per-(search, protein_group) modification flags for the heatmap PTM filter. Live, "does
        # this protein carry a modification" costs 16.4-90.9s depending on sample count against a
        # PUBLIC, anonymous, auto-firing endpoint — so precomputed offline by
        # ingest/refresh_search_ptm.py. Ids, booleans and counts only — no filename, path, or person.
        "delimp_search_protein_ptm",
    }
)

# INTERNAL MODE — admits the PRIVATE provenance/customer tables and reveals real names. There are
# TWO ways it turns on, and they compose:
#   (a) DEPLOYMENT-WIDE, env DELIMP_INTERNAL_MODE=1 — every request is internal. This is the legacy
#       fran-confidential (HF-private) deployment + local dev convenience.
#   (b) PER-REQUEST, set by the auth middleware from the SSO principal — used by the SINGLE merged
#       deployment: anonymous callers get the public layer; only an authenticated, group-authorized
#       caller gets the confidential layer, for THAT request only.
# The allowlist below is therefore evaluated PER REQUEST against is_internal(); the private tables are
# never reachable unless this specific request is internal. PUBLIC_TABLES/FORBIDDEN_TABLES stay the
# PUBLIC (base) sets; the internal tables are folded in only when is_internal() is true.
INTERNAL_MODE: bool = os.environ.get("DELIMP_INTERNAL_MODE") == "1"  # (a) deployment-wide force
_INTERNAL_TABLES = frozenset({"delimp_search_provenance",
                              "coreomics_submissions_cache", "coreomics_samples_cache",
                              "delimp_submission_service_dir", "delimp_service_dir_inventory",
                              "delimp_pi_profile", "delimp_lab_institute_override",
                              "delimp_ingest_manifest",
                              # FRAN-QC health scan + self-healing event log (written by the Hive scan;
                              # paths/job ids/hostnames) — staff-only /qc page, so internal-only.
                              "delimp_qc_scan", "delimp_qc_event"})

# Per-request ACCESS SCOPE — the tiered portal. The auth middleware sets this once per request from
# the SSO principal. Tiers:
#   "public" — anonymous / unmatched: sanitized aggregate corpus only.
#   "lab"    — a logged-in user whose email matches a CoreOmics PI/submitter: may read the confidential
#              tables BUT only for their OWN submissions (scope["submission_ids"]); global views stay
#              sanitized (no cross-lab name reveal).
#   "full"   — Proteomics Core staff: everything (the legacy confidential view).
# Two layers read this:
#   is_internal()  -> may the SQL touch the private tables at all? True for full AND lab (lab queries
#                     MUST additionally self-filter to scope["submission_ids"]).
#   is_full()      -> the unrestricted view: drives the global name-reveal + the all-labs directory.
_PUBLIC_SCOPE = {"tier": "public"}
_scope_ctx: contextvars.ContextVar[dict] = contextvars.ContextVar("fran_scope", default=_PUBLIC_SCOPE)


def set_scope(scope: dict | None) -> None:
    """Set the CURRENT request's access scope (auth middleware, once per request)."""
    _scope_ctx.set(scope or _PUBLIC_SCOPE)


def get_scope() -> dict:
    return _scope_ctx.get()


def access_tier() -> str:
    if INTERNAL_MODE:
        return "full"
    return _scope_ctx.get().get("tier", "public")


def scoped_submission_ids():
    """For a 'lab' request, the submission_ids the caller is allowed to see; None for full/public."""
    return _scope_ctx.get().get("submission_ids")


def set_internal(value: bool) -> None:
    """Back-compat shim: True => full scope, False => public. (New code uses set_scope.)"""
    _scope_ctx.set({"tier": "full"} if value else _PUBLIC_SCOPE)


def is_internal() -> bool:
    """May THIS request's SQL touch the private/confidential tables? True for full + lab (env force =
    full). Lab requests are additionally responsible for filtering to their own submission_ids."""
    return access_tier() in ("full", "lab")


def is_full() -> bool:
    """Unrestricted confidential view (Proteomics Core staff or env force) — drives the global
    name-reveal and the cross-lab directory. Fail-closed: defaults to False."""
    return access_tier() == "full"


@contextmanager
def elevated():
    """Temporarily run as 'full' for a trusted, FIXED internal query (e.g. the auth-time lookup that
    maps a login email -> their CoreOmics submissions, which must read coreomics_* BEFORE the request's
    real scope is known). Restores the prior scope afterward. Never gated on user input."""
    tok = _scope_ctx.set({"tier": "full"})
    try:
        yield
    finally:
        _scope_ctx.reset(tok)


# Belt-and-suspenders: tables we must never name. Used as an assertion guard.
# _assert_allowlisted() checks this FIRST and raises, so a forbidden table can't be reached even if
# it somehow appears in PUBLIC_TABLES. The coreomics caches are forbidden in the PUBLIC layer; for an
# INTERNAL request they're explicitly un-forbidden (and allowlisted) so the confidential layer can
# read them. delimp_*_internal stay forbidden everywhere (unused).
_FORBIDDEN_BASE = frozenset({
    "delimp_searches_internal",
    "delimp_raw_files_internal",
    "coreomics_submissions_cache",
    "coreomics_samples_cache",
})
FORBIDDEN_TABLES: frozenset[str] = _FORBIDDEN_BASE  # public (base); narrowed per-request when internal


class GovernanceError(RuntimeError):
    """Raised when a query would touch a non-allowlisted table."""


# --- PG Farm service-account auth -------------------------------------------
# The service-account `secret` is NOT the DB password: it must be exchanged for a
# short-lived (7-day) JWT at /auth/service-account/login, and the JWT is the password.
# We mint+cache that JWT here and refresh it before expiry, so the Space never goes
# stale (set DELIMP_PG_SECRET to the service-account secret and you're done).
# See docs/PGFARM_SERVICE_ACCOUNT_AUTH.md.
_tok: dict[str, Any] = {"jwt": None, "exp": 0.0}
_tok_lock = threading.Lock()


def _mint_jwt(secret: str, user: str, host: str) -> str:
    import json as _json
    import time as _time
    import urllib.request as _u
    with _tok_lock:
        if _tok["jwt"] and _time.time() < _tok["exp"]:
            return _tok["jwt"]
        body = _json.dumps({"username": user, "secret": secret}).encode()
        req = _u.Request(f"https://{host}/auth/service-account/login", data=body,
                         headers={"Content-Type": "application/json"})
        d = _json.loads(_u.urlopen(req, timeout=30).read().decode())
        _tok["jwt"] = d["access_token"]
        # refresh a day before expiry (default 7 days) to avoid edge-of-expiry failures
        _tok["exp"] = _time.time() + max(int(d.get("expires_in", 604800)) - 86400, 60)
        return _tok["jwt"]


def _conn_kwargs() -> dict[str, Any]:
    host = os.environ.get("DELIMP_PG_HOST", "pgfarm.library.ucdavis.edu")
    port = int(os.environ.get("DELIMP_PG_PORT", "5432"))
    dbname = os.environ.get(
        "DELIMP_PG_DB", "uc-davis-genome-center-proteomics-core/delimp"
    )
    user = os.environ.get("DELIMP_PG_USER", "genome-proteomics-service-account")
    sslmode = os.environ.get("DELIMP_PG_SSLMODE", "require")

    # Gather the credential from any of the supported env vars / files (priority order).
    cred = os.environ.get("DELIMP_PG_SECRET") or os.environ.get("DELIMP_PG_PASSWORD")
    if not cred:
        for var in ("DELIMP_PG_SECRET_FILE", "DELIMP_PG_TOKEN_FILE"):
            fp = os.environ.get(var)
            if fp and os.path.exists(fp):
                cred = open(fp).read().strip()
                break
    if not cred:
        raise GovernanceError(
            "No DB credential. Set DELIMP_PG_SECRET (or DELIMP_PG_PASSWORD) to the PG Farm "
            "service-account secret (or a current JWT) as an HF Secret."
        )
    # Auto-detect: a JWT (eyJ..., two dots) is used directly; anything else is treated as a
    # service-account SECRET and exchanged for a self-refreshing JWT. So it works whether the
    # secret lives in DELIMP_PG_SECRET or DELIMP_PG_PASSWORD, holding a JWT or a secret.
    is_jwt = cred.startswith("eyJ") and cred.count(".") == 2
    password = cred if is_jwt else _mint_jwt(cred, user, host)

    return dict(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
        sslmode=sslmode,
        connect_timeout=20,
        # Notice a dead connection. Without these a database restart or a dropped network path
        # leaves a read waiting for ever with no error: every worker ends up waiting, and the
        # whole site, /health included, stops answering until the app is restarted (2026-12-31).
        # The server is probed after 30 s of silence and given up on after about a minute more.
        keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=6,
        # Force a read-only session at the server. Any write attempt errors.
        options="-c default_transaction_read_only=on -c statement_timeout=30000",
        application_name="delimp-corpus-browser",
    )


class _Pool:
    """Lazy, thread-safe connection pool with read-only sessions."""

    def __init__(self) -> None:
        self._pool: psycopg2.pool.ThreadedConnectionPool | None = None
        self._lock = threading.Lock()

    def _ensure(self) -> psycopg2.pool.ThreadedConnectionPool:
        if self._pool is None:
            with self._lock:
                if self._pool is None:
                    self._pool = psycopg2.pool.ThreadedConnectionPool(
                        minconn=1,
                        maxconn=int(os.environ.get("DELIMP_PG_MAXCONN", "6")),
                        **_conn_kwargs(),
                    )
        return self._pool

    def _reset(self):
        """Drop the pool + cached JWT so the next connection re-mints a fresh token."""
        with self._lock:
            try:
                if self._pool is not None:
                    self._pool.closeall()
            except Exception:  # noqa: BLE001
                pass
            self._pool = None
        _tok["jwt"] = None
        _tok["exp"] = 0.0

    @contextmanager
    def connection(self):
        try:
            pool = self._ensure()
            conn = pool.getconn()
        except psycopg2.OperationalError:
            # likely an expired JWT / rotated secret -> rebuild with a fresh token, retry once
            self._reset()
            pool = self._ensure()
            conn = pool.getconn()
        try:
            conn.set_session(readonly=True, autocommit=True)
            yield conn
        finally:
            pool.putconn(conn)


_POOL = _Pool()

# Resilience under heavy ingestion load on the shared PG Farm cluster (see query()):
# default per-statement timeout (fail fast, never the 30s connection cap) + one retry on a
# transient stall. Overridable via env so it can be tuned without a redeploy.
_DEFAULT_TIMEOUT_MS = int(os.environ.get("DELIMP_QUERY_TIMEOUT_MS", "12000"))
# 3 attempts: during a heavy ingest batch a live read can stall through 1-2 attempts; a 3rd
# usually lands in a gap. Each attempt is bounded by the timeout, so worst case stays well under
# the connection cap. Tunable via env.
_QUERY_ATTEMPTS = int(os.environ.get("DELIMP_QUERY_ATTEMPTS", "3"))


def _assert_allowlisted(tables: Iterable[str]) -> None:
    # Evaluate the allowlist for THIS request: an internal request additionally admits the private
    # tables (and un-forbids the coreomics caches); a public request gets only the base public set.
    internal = is_internal()
    allowed = (PUBLIC_TABLES | _INTERNAL_TABLES) if internal else PUBLIC_TABLES
    forbidden = (FORBIDDEN_TABLES - _INTERNAL_TABLES) if internal else FORBIDDEN_TABLES
    for t in tables:
        tl = t.lower().strip()
        if tl in forbidden:
            raise GovernanceError(f"Refusing to query forbidden table: {t!r}")
        if tl not in allowed:
            raise GovernanceError(
                f"Table {t!r} is not in the public-layer allowlist."
            )


def query(
    sql: str,
    params: Sequence[Any] | dict[str, Any] | None = None,
    *,
    tables: Iterable[str],
    fetch: str = "all",
    timeout_ms: int | None = None,
    work_mem: str | None = None,
) -> Any:
    """Run a parameterized, read-only SELECT.

    Args:
      sql: SQL text with %s / %(name)s placeholders ONLY. Never interpolate
           user input into this string.
      params: psycopg2 params bound to the placeholders.
      tables: the set of public tables this query reads — validated against the
              allowlist before execution. This is the structural guard that
              makes querying the internal layer impossible.
      fetch: "all" | "one" | "val" | "none" | "tuples" (all rows as plain tuples).
      timeout_ms: optional per-statement timeout. Lets heavy precursor-heap reads
              (scatter sample, big aggregates) fail fast and release their pooled
              connection instead of holding it for the full 30s connection-level
              timeout — which is what exhausts the pool and 503s the dashboard
              when PG Farm's bulk heap reads are degraded. Reset afterwards so the
              pooled connection's default (30s) is never contaminated.
      work_mem: optional per-statement work_mem (e.g. "256MB") for a query whose cost is
              dominated by a SORT SPILLING TO DISK rather than by I/O. The server default is
              4MB, which is right for ordinary reads and catastrophic for a big
              COUNT(DISTINCT ...) GROUP BY: measured on gene ALB (45 protein groups,
              1.74M precursor rows) 4MB took 31.6s, 64MB 10.6s, 256MB 3.3s — same plan, same
              rows, the difference is entirely external merge vs in-memory quicksort.
              Use SPARINGLY: this is memory on the SHARED PG Farm cluster, and the bound is
              maxconn (6) x this value. Reset afterwards, exactly like statement_timeout.
    """
    _assert_allowlisted(tables)
    stripped = sql.lstrip().lower()
    if not (stripped.startswith("select") or stripped.startswith("with")):
        raise GovernanceError("Only SELECT/WITH statements are permitted.")

    # PG Farm is a SHARED cluster; during heavy ingestion even a tiny indexed read can
    # intermittently stall for tens of seconds (observed: the same 246-row read taking 40s, then
    # 3s seconds later). Two defenses, applied to EVERY query so no endpoint can hang:
    #  1. a default per-statement timeout (so a stall fails in ~eff_timeout, never the 30s
    #     connection cap), and
    #  2. one automatic retry on a transient stall (statement-timeout cancel / dropped conn) — a
    #     fresh pooled connection usually lands on a fast moment. Genuinely-slow queries that pass
    #     an explicit short timeout_ms still fail fast (their caller degrades gracefully).
    eff_timeout = timeout_ms if timeout_ms is not None else _DEFAULT_TIMEOUT_MS
    last_exc = None
    for attempt in range(_QUERY_ATTEMPTS):
        try:
            with _POOL.connection() as conn:
                # fetch="tuples": plain tuples, for the few reads that return hundreds of thousands of
                # rows. A RealDictRow costs about 2 kB each; 500,000 of them took the 1.75 GB app down.
                factory = None if fetch == "tuples" else psycopg2.extras.RealDictCursor
                with conn.cursor(cursor_factory=factory) as cur:
                    cur.execute("SET statement_timeout = %s", (int(eff_timeout),))
                    if work_mem:
                        cur.execute("SET work_mem = %s", (work_mem,))
                    try:
                        cur.execute(sql, params)
                        if fetch in ("all", "tuples"):
                            return cur.fetchall()
                        if fetch == "one":
                            return cur.fetchone()
                        if fetch == "val":
                            row = cur.fetchone()
                            if not row:
                                return None
                            return next(iter(row.values()))
                        return None
                    finally:
                        try:
                            cur.execute("SET statement_timeout = 30000")
                            if work_mem:
                                cur.execute("RESET work_mem")
                        except Exception:  # noqa: BLE001 - conn returns to pool either way
                            pass
        except (psycopg2.errors.QueryCanceled, psycopg2.OperationalError,
                psycopg2.InterfaceError) as e:
            # transient under ingestion load -> retry once on a fresh connection.
            # EXCEPT a cancel under an explicit short timeout_ms: that caller chose its own bound
            # precisely because the query is known-slow, so retrying just spends the bound twice and
            # doubles the caller's worst case (the peptide substring scan took 2x4s per statement,
            # 4 statements per search -> the request hung long enough to look like a dead page).
            last_exc = e
            if isinstance(e, psycopg2.errors.QueryCanceled) and timeout_ms is not None:
                raise
            if attempt + 1 < _QUERY_ATTEMPTS:
                continue
            raise
    raise last_exc  # unreachable, for type-checkers


def estimate_rows(relname: str) -> int | None:
    """Planner row-count estimate (pg_class.reltuples) for an allowlisted table.

    Instant regardless of table size — used for the dashboard "snapshot" cards so
    an exact COUNT(*) over millions of rows never blocks (or times out) a page load.
    Catalog read only; relname is validated against the public allowlist.
    """
    _assert_allowlisted([relname])
    try:
        with _POOL.connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT c.reltuples::bigint AS est FROM pg_class c "
                    "WHERE c.relname = %s AND c.relkind = 'r' "
                    "ORDER BY c.reltuples DESC LIMIT 1",
                    (relname,),
                )
                row = cur.fetchone()
        if not row or row["est"] is None or row["est"] < 0:
            return None
        return int(row["est"])
    except Exception:  # noqa: BLE001 - dashboard degrades to "—", never 503s
        return None


def estimate_distinct(relname: str, column: str) -> int | None:
    """Planner distinct-value estimate (pg_stats.n_distinct) for a column.

    n_distinct is either an absolute estimate (>= 0) or the negative of the
    distinct/rows ratio (< 0, when distinctness scales with table size); resolve
    the ratio form against reltuples. Returns None if the column was never
    ANALYZEd (caller shows "—" rather than running a multi-second COUNT DISTINCT).
    """
    _assert_allowlisted([relname])
    try:
        with _POOL.connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT n_distinct FROM pg_stats "
                    "WHERE tablename = %s AND attname = %s LIMIT 1",
                    (relname, column),
                )
                row = cur.fetchone()
        if not row or row["n_distinct"] is None:
            return None
        nd = float(row["n_distinct"])
        if nd >= 0:
            return int(round(nd))
        rows = estimate_rows(relname)
        if rows is None:
            return None
        return int(round(-nd * rows))
    except Exception:  # noqa: BLE001
        return None


def estimate_non_null(relname: str, column: str) -> int | None:
    """Estimated count of non-NULL values in a column = reltuples * (1 - null_frac)."""
    _assert_allowlisted([relname])
    try:
        with _POOL.connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT null_frac FROM pg_stats "
                    "WHERE tablename = %s AND attname = %s LIMIT 1",
                    (relname, column),
                )
                row = cur.fetchone()
        rows = estimate_rows(relname)
        if rows is None:
            return None
        null_frac = float(row["null_frac"]) if row and row["null_frac"] is not None else 0.0
        return int(round(rows * (1.0 - null_frac)))
    except Exception:  # noqa: BLE001
        return None


def estimate_value_distribution(relname: str, column: str) -> list[dict[str, Any]] | None:
    """Approximate value->count distribution from pg_stats (most_common_vals x
    reltuples). Instant, used for low-cardinality columns like `charge` where an
    exact GROUP BY over millions of rows would hit the statement timeout.
    Returns None if the column was never ANALYZEd."""
    _assert_allowlisted([relname])
    try:
        rows_total = estimate_rows(relname)
        with _POOL.connection() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT most_common_vals::text AS vals, most_common_freqs AS freqs "
                    "FROM pg_stats WHERE tablename = %s AND attname = %s LIMIT 1",
                    (relname, column),
                )
                row = cur.fetchone()
        if not row or not row["vals"] or not row["freqs"] or rows_total is None:
            return None
        # most_common_vals renders as a Postgres array literal: "{2,3,4}"
        vals = [v for v in row["vals"].strip("{}").split(",") if v != ""]
        freqs = list(row["freqs"])
        out = []
        for v, f in zip(vals, freqs):
            out.append({"value": v.strip('"'), "n": int(round(float(f) * rows_total))})
        return out
    except Exception:  # noqa: BLE001
        return None


def healthcheck() -> dict[str, Any]:
    """Confirm connectivity + that the session is genuinely read-only."""
    out: dict[str, Any] = {"connected": False, "read_only": None, "error": None}
    try:
        ro = query(
            "SELECT current_setting('transaction_read_only') AS ro",
            tables=["delimp_schema_version"],  # not actually read; allowlisted no-op
            fetch="val",
        )
        out["connected"] = True
        out["read_only"] = ro
    except Exception as exc:  # noqa: BLE001 - surface to caller
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# ---------------------------------------------------------------------------
# Lightweight in-process TTL cache for the expensive aggregate dashboard
# queries, so "watch it populate" refreshes stay cheap. Short TTL so the
# numbers still visibly grow as ingest proceeds.
# ---------------------------------------------------------------------------
class TTLCache:
    def __init__(self, ttl_seconds: float = 20.0) -> None:
        self.ttl = ttl_seconds
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get_or_set(self, key: str, producer):
        now = time.time()
        with self._lock:
            hit = self._store.get(key)
            if hit and (now - hit[0]) < self.ttl:
                return hit[1]
        value = producer()
        # Do NOT cache a falsy result (None / {} / []). For these cached aggregates an empty value
        # means a transient failure (timeout under load, matview mid-refresh) — caching it would
        # stick the failure for the whole TTL (the bug that left the proteins showcase "not ready"
        # for 30 min after a blip). Leaving it uncached means the next request simply retries.
        # Nor a PARTIAL one: a producer that lost one of its blocks to a timeout marks the dict
        # "_partial", and it is returned once but not kept, so the next request retries instead of
        # showing "Organisms 0" for the whole TTL.
        if value and not (isinstance(value, dict) and value.get("_partial")):
            with self._lock:
                self._store[key] = (now, value)
        return value

    def cached(self, key: str):
        """Return the live (non-expired) cached value for key, else None. Lets a caller decide
        for itself whether a freshly-produced result is worth caching (e.g. cache only on full
        success, so a degraded/partial result self-heals on the next request instead of sticking
        for the whole TTL)."""
        now = time.time()
        with self._lock:
            hit = self._store.get(key)
            if hit and (now - hit[0]) < self.ttl:
                return hit[1]
        return None

    def put(self, key: str, value) -> None:
        if value:
            with self._lock:
                self._store[key] = (time.time(), value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


CACHE = TTLCache(ttl_seconds=float(os.environ.get("DELIMP_CACHE_TTL", "20")))
# Long-TTL cache for expensive corpus-wide leaderboards (snapshots, not live).
SLOW_CACHE = TTLCache(ttl_seconds=float(os.environ.get("DELIMP_SLOW_CACHE_TTL", "1800")))
