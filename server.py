"""Offendersearch MCP server.

Exposes the nationwide sex-offender search API (apps/api, deployed to Cloud Run)
as Model Context Protocol tools so any MCP client — Claude Desktop, the Claude
API, or another agent runtime — can search all 58 registries with scored,
provenance-tagged results.

This is a THIN PROXY. It contains no scraping/matching logic; every tool maps its
arguments onto a documented REST endpoint (see docs/openapi.yaml) and returns the
API's already-normalized JSON. The normalized record shape is defined in
packages/contract/schema.py and documented field-by-field in
docs/FIELD-DICTIONARY.md.

Transports (built on the official `mcp` Python SDK's FastMCP):
  * stdio           — local clients (Claude Desktop). `python server.py` (default).
  * streamable-http — remote/Cloud Run. `MCP_TRANSPORT=streamable-http python server.py`
                      or `uvicorn server:http_app` (see Dockerfile).

Authentication (never hardcoded):
  The upstream API authenticates with an API key in the `X-API-Key` header. The
  key is resolved per call in this order:
    1. an `X-API-Key` header forwarded on the incoming MCP HTTP request
       (multi-tenant: each client sends its own key — matches the published
       Claude Desktop config), else
    2. the OFFENDERSEARCH_API_KEY environment variable (single-tenant / stdio).
  The public coverage tool (get_registry_coverage) needs no key.
"""
from __future__ import annotations

import os
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field

# --------------------------------------------------------------------------- #
# Configuration (all via env — nothing sensitive is hardcoded)
# --------------------------------------------------------------------------- #
API_BASE_URL = os.environ.get(
    "OFFENDERSEARCH_API_URL",
    "https://offendersearch-api-guyoiy7nvq-uc.a.run.app",
).rstrip("/")

# Single-tenant fallback key (stdio / local). For HTTP the per-request header wins.
ENV_API_KEY = os.environ.get("OFFENDERSEARCH_API_KEY", "").strip()

# Upstream request timeout. The sync search endpoint is cache-only and fast, but
# a wide fan-out can take a few seconds; keep headroom.
HTTP_TIMEOUT_S = float(os.environ.get("OFFENDERSEARCH_HTTP_TIMEOUT", "60"))

# stateless_http=True so each HTTP request is self-contained — required for a
# horizontally-scaled Cloud Run deployment with no sticky sessions.
mcp = FastMCP(
    "offendersearch",
    instructions=(
        "Search United States sex-offender registries — all 50 states, DC, and "
        "the US territories, 58 registries total. Use "
        "search_offenders for one person/location lookup, batch_search for many "
        "at once, and get_registry_coverage to see which registries are covered "
        "and their health. Results are scored (matchConfidence), de-duplicated "
        "across registries, and carry per-source provenance the agent can cite. "
        "This data is for lawful use only."
    ),
    stateless_http=True,
    # Hosted remote server: keep DNS-rebinding protection on, but teach it
    # the real mapped domain (the default allowlist is localhost-only).
    transport_security=TransportSecuritySettings(
        allowed_hosts=["mcp.offendersearch.app", "mcp.offendersearch.app:443"],
    ),
)


# --------------------------------------------------------------------------- #
# Auth + HTTP helpers
# --------------------------------------------------------------------------- #
def _resolve_api_key(ctx: Context | None) -> str:
    """Per-request header first (HTTP multi-tenant), then env (stdio)."""
    if ctx is not None:
        try:
            request = ctx.request_context.request  # starlette Request on HTTP
            if request is not None:
                forwarded = request.headers.get("x-api-key")
                if forwarded:
                    return forwarded.strip()
        except Exception:
            # stdio transport has no HTTP request; fall through to env.
            pass
    return ENV_API_KEY


def _auth_headers(ctx: Context | None) -> dict[str, str]:
    key = _resolve_api_key(ctx)
    if not key:
        raise ValueError(
            "No API key available. Send an 'X-API-Key' header on the MCP request "
            "or set the OFFENDERSEARCH_API_KEY environment variable."
        )
    return {"X-API-Key": key, "Accept": "application/json"}


async def _request(
    method: str,
    path: str,
    *,
    ctx: Context | None,
    json: Any | None = None,
    require_key: bool = True,
) -> Any:
    """Call the upstream API and return parsed JSON (or raise a clear error)."""
    headers = _auth_headers(ctx) if require_key else {"Accept": "application/json"}
    url = f"{API_BASE_URL}{path}"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        resp = await client.request(method, url, headers=headers, json=json)
    if resp.status_code >= 400:
        # Surface the API's error body (FastAPI {detail: ...}) to the model.
        detail: Any
        try:
            detail = resp.json()
        except Exception:
            detail = resp.text
        raise ValueError(f"Offendersearch API {resp.status_code} for {path}: {detail}")
    if not resp.content:
        return None
    return resp.json()


# --------------------------------------------------------------------------- #
# Tool: search_offenders  ->  POST /v1/search
# --------------------------------------------------------------------------- #
@mcp.tool()
async def search_offenders(
    ctx: Context,
    first_name: Annotated[str | None, Field(description="Given name, e.g. 'John'.")] = None,
    last_name: Annotated[
        str | None, Field(description="Surname — the primary match key, e.g. 'Smith'.")
    ] = None,
    dob: Annotated[
        str | None,
        Field(description="Date of birth 'YYYY-MM-DD'. Improves match precision; drives dobVerification (dob_match / year_match)."),
    ] = None,
    age: Annotated[
        int | None,
        Field(description="Age filter, used when DOB is unknown. Matched +/-1 year for birthday drift.", ge=0, le=130),
    ] = None,
    city: Annotated[str | None, Field(description="Residence city filter.")] = None,
    state: Annotated[
        str | None,
        Field(description="2-letter state/territory code (e.g. 'IL', 'PR'), or the full name. A residence FILTER — it does NOT change which registries run; all 58 are still searched. It filters as a UNION: a record is kept when it has an address in that state OR that state's registry is the one holding it. Each record carries `registrationState` and `addressStates` so you can tell which half matched; for the registration half alone, pass `jurisdictions` instead."),
    ] = None,
    zipcode: Annotated[str | None, Field(description="Residence ZIP (first 5 digits used).")] = None,
    address: Annotated[
        str | None, Field(description="Fuzzy street-address filter (every token must appear in some record address).")
    ] = None,
    lat: Annotated[float | None, Field(description="Latitude for a GIS radius search (pair with lng).")] = None,
    lng: Annotated[float | None, Field(description="Longitude for a GIS radius search (pair with lat).")] = None,
    radius_miles: Annotated[
        float | None,
        Field(description="GIS radius in miles around lat/lng. Defaults to 1 when a point is given; capped at 100.", gt=0, le=100),
    ] = None,
    q: Annotated[
        str | None,
        Field(description="Free-text search across name/alias/address/city/state/zip (all tokens must appear)."),
    ] = None,
    jurisdictions: Annotated[
        list[str] | None,
        Field(description="Registry codes to query (e.g. ['IL','NSOPW']). Omit/null = ALL 58 registries. See get_registry_coverage for codes."),
    ] = None,
    match: Annotated[
        Literal["strict", "balanced", "broad"],
        Field(description="Fuzzy tolerance: strict=exact; balanced=nicknames/variants/initials/typos on first name, exact last; broad=also prefix/typo on last name."),
    ] = "balanced",
    freshness: Annotated[
        # TWO tiers, and the DEFAULT IS DAILY — matching SearchRequest.freshness and the
        # billing map (anything not "weekly" bills as daily). The third value "standard"
        # was still declared here AND was the default, so every MCP call silently asked
        # for the 90-DAY window while being billed at the daily rate: the stalest data
        # at the highest price, on the path a customer never sees.
        Literal["daily", "weekly"],
        Field(description="Cache/pricing tier: daily=<=24h (default), weekly=<=7d."),
    ] = "daily",
    location_scoped: Annotated[
        bool,
        Field(description="OPT-IN ONLY, and never inferred from `state`. If true AND a state is set, run only the registries covering that state instead of all 58. It is a cost knob that COSTS RECALL: anyone registered by another state's registry while residing in the requested state is excluded (7.0% of records). The response reports counts.sourcesSkippedByScope and a NARROWED SEARCH warning when it applies. Leave it false unless the caller explicitly wants the cheaper, narrower search."),
    ] = False,
    extensive: Annotated[
        bool,
        Field(description="If true, request extensive detail (retains offenses[], stateData, images). A light call drops them."),
    ] = False,
    deadline_ms: Annotated[
        int,
        Field(description="Max time to wait, in ms (default 120000 / 2 min). Lower for a faster bounded response; partial results return status='partial'.", gt=0),
    ] = 120000,
) -> dict:
    """Search US sex-offender registries for one person and/or location.

    Fans out across all 58 registries (or the ones named in `jurisdictions`),
    de-duplicates people across registries, scores each match, and returns the
    normalized records. Supply whatever identifiers you have — all args are
    optional but at least a name, location, or free-text `q` should be given.

    Returns a SearchResponse object (docs/openapi.yaml / FIELD-DICTIONARY.md):
      - status: 'complete' | 'partial'  (partial = a source errored, or a source
        could not be searched to completion)
      - counts: { records, sourcesQueried, sourcesIncomplete }
      - warnings: [str] — ALWAYS present, `[]` when the search ran clean
      - sourceStatus: [ { source, status, matched, fromCache, note,
        incomplete, incompleteReason } ]  per-registry outcome

    ★ READ `counts.sourcesIncomplete` BEFORE REPORTING A RESULT. Above 0, `records`
    is a LOWER BOUND: those registries could not be searched to the end, and an
    empty or short result is NOT evidence that a person is unregistered. Say so.
    `warnings[0]` states it in plain language; relay it rather than summarising it
    away.
      - records: [ Record ], each with:
          recordId, matchConfidence, matchBasis[],
          name {first, middle, last, suffix, full}, aliases[], nicknames[],
          dob, dobPrecision, age, sex, race, ethnicity, height, weight,
          eyeColor, hairColor, marks, addresses[{type,line1,city,county,state,zipcode,lat,lng}],
          offense {crime,statute,riskLevel,tier,convictionDate,...}, flags{absconder,predator},
          source {jurisdiction,registryName,recordUrl,scrapedAt,sourceUpdatedAt}, sources[],
          dobVerification, unverified
          (offenses[], stateData, images[] are populated only when extensive=true)

    Auth: uses the caller's X-API-Key (request header or OFFENDERSEARCH_API_KEY env).
    """
    query: dict[str, Any] = {}
    if first_name is not None:
        query["firstName"] = first_name
    if last_name is not None:
        query["lastName"] = last_name
    if dob is not None:
        query["dob"] = dob
    if age is not None:
        query["age"] = age
    if city is not None:
        query["city"] = city
    if state is not None:
        query["state"] = state
    if zipcode is not None:
        query["zipcode"] = zipcode
    if address is not None:
        query["address"] = address
    if lat is not None:
        query["lat"] = lat
    if lng is not None:
        query["lng"] = lng
    if radius_miles is not None:
        query["radiusMiles"] = radius_miles
    if q is not None:
        query["q"] = q

    body: dict[str, Any] = {
        "query": query,
        "match": match,
        "freshness": freshness,
        "locationScoped": location_scoped,
        "deadlineMs": deadline_ms,
    }
    if jurisdictions:
        body["jurisdictions"] = jurisdictions
    if extensive:
        body["include"] = ["extensive"]

    return await _request("POST", "/v1/search", ctx=ctx, json=body)


# --------------------------------------------------------------------------- #
# Tool: batch_search  ->  POST /v1/batch
# --------------------------------------------------------------------------- #
@mcp.tool()
async def batch_search(
    ctx: Context,
    queries: Annotated[
        list[dict],
        Field(description=(
            "List of query objects (max 1000). Each may set any of: firstName, "
            "lastName, dob (YYYY-MM-DD), age, city, state, zipcode, address, lat, "
            "lng, radiusMiles, q. One row in = one result out, in input order."
        )),
    ],
    jurisdictions: Annotated[
        list[str] | None,
        Field(description="Registry codes applied to EVERY row (e.g. ['FL','TX']). Omit = all 58 registries."),
    ] = None,
    match: Annotated[
        Literal["strict", "balanced", "broad"],
        Field(description="Fuzzy tolerance applied to every row (see search_offenders)."),
    ] = "balanced",
    freshness: Annotated[
        Literal["daily", "weekly"],
        Field(description="Cache/pricing tier applied to every row: daily=<=24h "
                          "(default), weekly=<=7d."),
    ] = "daily",
    location_scoped: Annotated[
        bool, Field(description="Apply per-state scoping to every row (see search_offenders).")
    ] = False,
    extensive: Annotated[
        bool, Field(description="Request extensive detail (offenses[], stateData, images) for every row.")
    ] = False,
) -> dict:
    """Run many person/location lookups in one call (row-in / row-out).

    Each row goes through the SAME engine as search_offenders, so a row's records
    are identical to what a single search would return. A row that fails is
    reported with status='error' in place and never aborts the batch. Max 1000 rows.

    Returns: { count, results: [ { index, status, counts{records,sourcesQueried,
    sourcesIncomplete}, warnings: [str], records: [Record], error? } ] } in input
    order. ★ A row with `counts.sourcesIncomplete > 0` could not be searched to the
    end — its `records` are a LOWER BOUND, not a clean 'no match'.

    Auth: uses the caller's X-API-Key (request header or OFFENDERSEARCH_API_KEY env).
    """
    envelope: dict[str, Any] = {
        "queries": queries,
        "match": match,
        "freshness": freshness,
        "locationScoped": location_scoped,
    }
    if jurisdictions:
        envelope["jurisdictions"] = jurisdictions
    if extensive:
        envelope["include"] = ["extensive"]

    return await _request("POST", "/v1/batch", ctx=ctx, json=envelope)


# --------------------------------------------------------------------------- #
# Tool: get_registry_coverage  ->  GET /v1/sources  (public, no key)
# --------------------------------------------------------------------------- #
@mcp.tool()
async def get_registry_coverage(ctx: Context) -> dict:
    """List every registry we cover plus its scope, legal status, and health.

    Public coverage catalog (no API key required). Use it to discover the
    `jurisdictions` codes accepted by search_offenders / batch_search and to
    check per-registry freshness/health before relying on a result.

    Returns: { count, registries: [ SourceInfo ] } where each SourceInfo is:
      - id: registry code (e.g. 'IL', 'NSOPW', 'PR')
      - name: human-readable registry name
      - covers: [state codes] a registry covers ('*' = national / all)
      - scope: 'state' | 'national'
      - status: 'live' | 'building'
      - legal: { commercialUse: 'allowed'|'restricted'|'prohibited'|'unknown' }
      - health: { lastSuccessAt, typicalLatencyMs, ageSeconds, freshFor }

    `health` is OPERATIONAL COVERAGE METADATA about our ingest schedule, published
    for transparency. It is NOT a quality warning about a search result: a search
    serves every registry's best available data regardless of `freshFor`, so a
    registry listing only 'weekly' still contributes its records to a
    freshness='daily' search. Do NOT tell a user their search results are stale,
    unreliable or out of date on the basis of these fields — they are not. The only
    completeness signal that belongs in an answer is `counts.sourcesIncomplete` /
    `warnings[]` from the search response itself.
    """
    sources = await _request("GET", "/v1/sources", ctx=ctx, require_key=False)
    sources = sources or []
    return {"count": len(sources), "registries": sources}


# --------------------------------------------------------------------------- #
# ASGI app for the streamable-HTTP transport (Cloud Run / uvicorn).
# --------------------------------------------------------------------------- #
http_app = mcp.streamable_http_app()


def main() -> None:
    """Entrypoint. Transport from MCP_TRANSPORT env (default stdio)."""
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport in ("http", "streamable-http", "streamable_http"):
        mcp.run(transport="streamable-http")
    elif transport == "sse":
        mcp.run(transport="sse")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
