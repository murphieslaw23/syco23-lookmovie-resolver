"""
SYCO23 — LookMovie Stream Resolver (Vercel function)

Uses the current LookMovie v2 API (lmscript.xyz). It returns the real HLS
stream links directly, so no ads are involved. The resolver code for every
source lives in api/_resolvers.py and the shared backend helpers live in
api/_backend_shared.py; both files are shared with the local backend.

Routes:
- GET /api/health
- GET /api/tmdb/{path}                  TMDB proxy, keeps the API key on the server
- GET /api/resolve/lookmovie?tmdb_id=550&title=Fight+Club&year=1999&type=movie
- GET /api/resolve/lookmovie?tmdb_id=1396&title=Breaking+Bad&year=2008&type=tv&season=1&episode=1
- GET /api/resolve/skonflix, /api/resolve/sto, /api/resolve/watchluna,
  /api/resolve/koddo, /api/resolve/streamxtv, /api/resolve/torrent
- GET /api/stream/proxy?url=...&sig=... playlist and video-part proxy
- GET /stream/proxy?url=...&sig=...     same handler

Vercel functions are stateless, so proxy links are signed with an HMAC instead
of kept in a memory allowlist. Only public host names are fetched.
"""

import hashlib
import hmac
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urljoin, urlparse

import httpx
from cachetools import TTLCache
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
# httpx logs every request URL at INFO, which would put the TMDB key in the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("syco23-resolver")

BUILD_ID = "3.11.0"
app = FastAPI(title="SYCO23 LookMovie Resolver", version=BUILD_ID)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"]
)

_API_DIR = Path(__file__).resolve().parent
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from _backend_shared import (  # noqa: E402
    _ResolveRequest,
    _health_payload,
    _prepare_tmdb_params,
    _proxy_stream,
    _require_token,
    _shape_success,
    resolve_dependency,
    resolve_for_source,
)
from _resolvers import (  # noqa: E402
    TMDB_API_KEY,
    TMDB_BASE,
    _public_host,
)

CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
CACHE_MAXSIZE = int(os.getenv("CACHE_MAXSIZE", "500"))
_cache: TTLCache = TTLCache(maxsize=CACHE_MAXSIZE, ttl=CACHE_TTL_SECONDS)

# Signs proxy links so a fresh function instance still trusts a link from an
# earlier resolve. TMDB_API_KEY is a server secret and stays identical across
# instances, so it doubles as the signing key.
PROXY_SECRET = (
    os.getenv("PROXY_SECRET") or TMDB_API_KEY or "syco23-lookmovie-proxy"
).encode()

URI_ATTR_RE = re.compile(r'(URI=")([^"]+)(")')

def _sign(url: str, proxy_index: Optional[int] = None) -> str:
    payload = url if proxy_index is None else "%s|%d" % (url, proxy_index)
    return hmac.new(PROXY_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def _valid_sig(url: str, sig: str, proxy_index: Optional[int] = None) -> bool:
    if not sig:
        return False
    if hmac.compare_digest(_sign(url, proxy_index), sig):
        return True
    # Links created before the proxy index was added are still valid for the
    # first proxy (or when only one proxy is configured).
    if proxy_index in (None, 0):
        return hmac.compare_digest(_sign(url), sig)
    return False


def _proxy_path(
    target: str, token: str = "", proxy_index: Optional[int] = None, src: str = ""
) -> str:
    """A path the browser can call on this deployment to read the target."""
    params = {"url": target, "sig": _sign(target, proxy_index)}
    if proxy_index is not None:
        params["p"] = str(proxy_index)
    if token:
        params["token"] = token
    if src:
        params["src"] = src
    return "/stream/proxy?" + urlencode(params)


def _rewrite_playlist(
    text: str, base_url: str, token: str = "", proxy_index: Optional[int] = None, src: str = ""
) -> str:
    """Point every playlist link back at the proxy, so the browser never calls the CDN."""
    out: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        if stripped.startswith("#"):
            def repl(match: "re.Match[str]") -> str:
                absolute = urljoin(base_url, match.group(2))
                return (
                    match.group(1)
                    + _proxy_path(absolute, token, proxy_index, src)
                    + match.group(3)
                )

            out.append(URI_ATTR_RE.sub(repl, line))
            continue
        out.append(_proxy_path(urljoin(base_url, stripped), token, proxy_index, src))
    return "\n".join(out) + "\n"


def _finalize(
    result: Dict[str, Any], source: str, tmdb_id: str, started: float
) -> Dict[str, Any]:
    """Add signed proxy links and the common success fields."""
    return _shape_success(
        result,
        source=source,
        tmdb_id=tmdb_id,
        started=started,
        ttl_seconds=CACHE_TTL_SECONDS,
        build_proxy_url=lambda url, src: _proxy_path(url, src=src),
    )



@app.get("/api/health")
@app.get("/api")
async def health() -> Any:
    return _health_payload(version=BUILD_ID, cache="memory")


@app.get("/api/tmdb/{path:path}")
async def tmdb_proxy(path: str, request: Request) -> Any:
    """Forward TMDB requests so the browser never sees the API key."""
    if not TMDB_API_KEY:
        raise HTTPException(status_code=503, detail="TMDB_API_KEY is not set for this deployment")
    params = _prepare_tmdb_params(request.query_params)
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(f"{TMDB_BASE}/{path}", params=params, timeout=20)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="TMDB request failed") from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="TMDB request failed")
    return JSONResponse(resp.json())


@app.get("/api/resolve/lookmovie")
@app.get("/api/resolve")
@app.get("/api")
async def resolve_lookmovie(
    req: _ResolveRequest = Depends(resolve_dependency("lookmovie")),
) -> Any:
    cached = _cache.get(req.key)
    if cached is not None:
        log.debug("Cache hit for tmdb_id=%s", req.tmdb_id)
        return JSONResponse(cached)

    started = time.time()
    result = await resolve_for_source("lookmovie", req)
    result = _finalize(result, "lookmovie", req.tmdb_id, started)
    _cache[req.key] = result
    return JSONResponse(result)


@app.get("/api/resolve/skonflix")
async def resolve_skonflix_route(
    req: _ResolveRequest = Depends(resolve_dependency("skonflix")),
) -> Any:
    cached = _cache.get(req.key)
    if cached is not None:
        return JSONResponse(cached)

    started = time.time()
    result = await resolve_for_source("skonflix", req)
    result = _finalize(result, "skonflix", req.tmdb_id, started)
    _cache[req.key] = result
    return JSONResponse(result)


@app.get("/api/resolve/sto")
async def resolve_sto_route(
    req: _ResolveRequest = Depends(resolve_dependency("sto")),
) -> Any:
    cached = _cache.get(req.key)
    if cached is not None:
        return JSONResponse(cached)

    started = time.time()
    result = await resolve_for_source("sto", req)
    result = _finalize(result, "sto", req.tmdb_id, started)
    _cache[req.key] = result
    return JSONResponse(result)


async def _resolve_cine_route(site: str, req: _ResolveRequest) -> Any:
    cached = _cache.get(req.key)
    if cached is not None:
        return JSONResponse(cached)
    started = time.time()
    result = await resolve_for_source(site, req)
    result = _finalize(result, site, req.tmdb_id, started)
    _cache[req.key] = result
    return JSONResponse(result)


@app.get("/api/resolve/watchluna")
async def resolve_watchluna_route(
    req: _ResolveRequest = Depends(resolve_dependency("watchluna")),
) -> Any:
    return await _resolve_cine_route("watchluna", req)


@app.get("/api/resolve/koddo")
async def resolve_koddo_route(
    req: _ResolveRequest = Depends(resolve_dependency("koddo")),
) -> Any:
    return await _resolve_cine_route("koddo", req)


@app.get("/api/resolve/streamxtv")
async def resolve_streamxtv_route(
    req: _ResolveRequest = Depends(resolve_dependency("streamxtv")),
) -> Any:
    cached = _cache.get(req.key)
    if cached is not None:
        return JSONResponse(cached)
    started = time.time()
    result = await resolve_for_source("streamxtv", req)
    result = _finalize(result, "streamxtv", req.tmdb_id, started)
    _cache[req.key] = result
    return JSONResponse(result)


@app.get("/api/resolve/torrent")
async def resolve_torrent_route(
    req: _ResolveRequest = Depends(resolve_dependency("torrent")),
) -> Any:
    cached = _cache.get(req.key)
    if cached is not None:
        return JSONResponse(cached)
    started = time.time()
    result = await resolve_for_source("torrent", req)
    result = _finalize(result, "torrent", req.tmdb_id, started)
    _cache[req.key] = result
    return JSONResponse(result)


@app.get("/api/stream/proxy")
@app.get("/stream/proxy")
async def stream_proxy(
    request: Request,
    url: str = Query(..., description="Full CDN URL, given by the resolver"),
    sig: str = Query("", description="Signature from the resolver"),
    token: str = Query("", description="Shared access token when ACCESS_TOKEN is set"),
    src: str = Query("", description="Stream source: lookmovie, skonflix, sto, watchluna, koddo, streamxtv or torrent"),
) -> Any:
    """Fetch a playlist or video part for the browser, with the right headers."""
    proxy_token = _require_token(request, token)
    target = url.strip()
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in ("http", "https")
        or not _public_host(host)
        or not _valid_sig(target, sig)
    ):
        raise HTTPException(
            status_code=403,
            detail="The resolver does not know this stream link. Press Play again to get a new one.",
        )

    return await _proxy_stream(
        request,
        target=target,
        host=host,
        src=src,
        token=proxy_token,
        rewrite_playlist=_rewrite_playlist,
        error_message=(
            "The stream server returned HTTP %d. Its network may block this server; "
            "try the local resolver."
        ),
        reject_private_redirect=True,
    )
