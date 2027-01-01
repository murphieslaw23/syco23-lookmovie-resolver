"""
SYCO23 — LookMovie Stream Resolver
FastAPI backend that resolves LookMovie HLS stream URLs and the other sources.

The resolver code for every source lives in api/_resolvers.py and the shared
backend helpers live in api/_backend_shared.py; both files are shared with the
Vercel function (api/index.py). This file keeps the local routes, cache, stream
allowlist and page serving.

LookMovie blocks most hosting networks (Vercel, AWS, Cloudflare). Run this on a
home or office network, or set LOOKMOVIE_PROXY to a proxy that LookMovie allows.
The stream CDN only accepts links from the IP that resolved them, so the same
proxy is used for resolve and stream calls. It also serves the frontend at / so
the page and the resolver share one origin (no CORS, no mixed content).

Caching: Redis when REDIS_URL is set, in-memory TTLCache otherwise.
"""

import json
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
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
# httpx logs every request URL at INFO, which would put the TMDB key in the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("syco23-resolver")

_APP_DIR = Path(__file__).resolve().parent
_API_DIR = _APP_DIR.parent / "api"
for _path in (str(_API_DIR), str(_APP_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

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
    tmdb_cache,
)

BUILD_ID = os.getenv("BUILD_ID", "3.11.0")
app = FastAPI(title="SYCO23 LookMovie Resolver", version=BUILD_ID)

# The frontend lives in ../public in the repo. Override with PAGE_DIR.
_default_page = Path(__file__).resolve().parent.parent / "public"
PAGE_DIR = Path(os.getenv("PAGE_DIR", str(_default_page)))

# allow the page to call a resolver on another origin (e.g. LAN address)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class MemoryCache:
    def __init__(self, maxsize: int, ttl: int):
        self._cache = TTLCache(maxsize=maxsize, ttl=ttl)

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        return self._cache.get(key)

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        self._cache[key] = value


class RedisCache:
    def __init__(self, redis_url: str, ttl: int):
        import redis.asyncio as redis

        self._redis = redis.from_url(redis_url, decode_responses=True)
        self._ttl = ttl

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        raw = await self._redis.get(key)
        return json.loads(raw) if raw else None

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        await self._redis.setex(key, ttl, json.dumps(value))


CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
CACHE_MAXSIZE = int(os.getenv("CACHE_MAXSIZE", "500"))
REDIS_URL = os.getenv("REDIS_URL", "")
if REDIS_URL:
    cache = RedisCache(REDIS_URL, CACHE_TTL_SECONDS)
    log.info("Using Redis cache")
else:
    cache = MemoryCache(CACHE_MAXSIZE, CACHE_TTL_SECONDS)
    log.info("Using in-memory cache (maxsize=%d, ttl=%ds)", CACHE_MAXSIZE, CACHE_TTL_SECONDS)

# Stream proxy: the browser only talks to this machine. The resolver fetches the
# playlist and the video parts from the CDN, so a network that blocks the CDN
# still plays. The proxy fetches only CDN hosts that a resolve gave us.
PROXY_HOSTS: set = set()  # CDN hosts that a resolve gave us

def _allow(url: str) -> None:
    """Remember a CDN host from a resolve, so the proxy may fetch it."""
    host = (urlparse(url).hostname or "").lower()
    if host and _public_host(host):
        PROXY_HOSTS.add(host)


def _remember(result: Dict[str, Any]) -> None:
    """Allow the hosts of a resolve result, so a cached answer still plays."""
    for item in result.get("playable_urls") or []:
        _allow(item.get("url", ""))
    for sub in result.get("subtitles") or []:
        _allow(sub.get("url", ""))


def _proxy_path(target: str, token: str = "", src: str = "") -> str:
    """A path the browser can call on this resolver to read the target."""
    params = {"url": target}
    if token:
        params["token"] = token
    if src:
        params["src"] = src
    return "/stream/proxy?" + urlencode(params)


def _rewrite_playlist(text: str, base_url: str, token: str = "", src: str = "") -> str:
    """Point every playlist link back at the proxy, so no CDN call leaves the browser."""
    out: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        if stripped.startswith("#"):
            def repl(match: "re.Match[str]") -> str:
                absolute = urljoin(base_url, match.group(2))
                _allow(absolute)
                return match.group(1) + _proxy_path(absolute, token, src) + match.group(3)

            out.append(re.sub(r'(URI=")([^"]+)(")', repl, line))
            continue
        target = urljoin(base_url, stripped)
        _allow(target)
        out.append(_proxy_path(target, token, src))
    return "\n".join(out) + "\n"


def _finalize(
    result: Dict[str, Any], source: str, tmdb_id: str, started: float
) -> Dict[str, Any]:
    """Add local proxy links, allow their hosts, and shape the success answer."""
    _shape_success(
        result,
        source=source,
        tmdb_id=tmdb_id,
        started=started,
        ttl_seconds=CACHE_TTL_SECONDS,
        build_proxy_url=lambda url, src: _proxy_path(url, src=src),
    )
    _remember(result)
    return result


def _cached_answer(cached: Dict[str, Any]) -> JSONResponse:
    """Return a cached local answer and allow its hosts for the stream proxy."""
    cached = dict(cached)
    cached["cached"] = True
    _remember(cached)
    return JSONResponse(cached)


async def _store_answer(key: str, result: Dict[str, Any]) -> None:
    """Write a local answer to the cache; a cache error must not block playback."""
    try:
        await cache.set(key, result, CACHE_TTL_SECONDS)
    except Exception as exc:
        log.warning("Cache write failed: %s", exc)



# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/health")
async def health():
    payload = _health_payload(
        version=BUILD_ID,
        cache="redis" if REDIS_URL else "memory",
    )
    payload["page"] = str(PAGE_DIR) if PAGE_DIR.exists() else None
    return payload


@app.get("/resolve/lookmovie")
@app.get("/api")
async def resolve_lookmovie(
    req: _ResolveRequest = Depends(resolve_dependency("lookmovie")),
):
    cached = await cache.get(req.key)
    if cached is not None:
        return _cached_answer(cached)

    started = time.time()
    result = await resolve_for_source("lookmovie", req)
    result = _finalize(result, "lookmovie", req.tmdb_id, started)
    await _store_answer(req.key, result)

    return JSONResponse(result)


@app.get("/resolve/skonflix")
async def resolve_skonflix_route(
    req: _ResolveRequest = Depends(resolve_dependency("skonflix")),
):
    cached = await cache.get(req.key)
    if cached is not None:
        return _cached_answer(cached)

    started = time.time()
    result = await resolve_for_source("skonflix", req)
    result = _finalize(result, "skonflix", req.tmdb_id, started)
    await _store_answer(req.key, result)
    return JSONResponse(result)


@app.get("/resolve/sto")
async def resolve_sto_route(
    req: _ResolveRequest = Depends(resolve_dependency("sto")),
):
    cached = await cache.get(req.key)
    if cached is not None:
        return _cached_answer(cached)

    started = time.time()
    result = await resolve_for_source("sto", req)
    result = _finalize(result, "sto", req.tmdb_id, started)
    await _store_answer(req.key, result)
    return JSONResponse(result)


async def _resolve_cine_route(site: str, req: _ResolveRequest) -> Any:
    cached = await cache.get(req.key)
    if cached is not None:
        return _cached_answer(cached)
    started = time.time()
    result = await resolve_for_source(site, req)
    result = _finalize(result, site, req.tmdb_id, started)
    await _store_answer(req.key, result)
    return JSONResponse(result)


@app.get("/resolve/watchluna")
async def resolve_watchluna_route(
    req: _ResolveRequest = Depends(resolve_dependency("watchluna")),
):
    return await _resolve_cine_route("watchluna", req)


@app.get("/resolve/koddo")
async def resolve_koddo_route(
    req: _ResolveRequest = Depends(resolve_dependency("koddo")),
):
    return await _resolve_cine_route("koddo", req)


@app.get("/resolve/streamxtv")
async def resolve_streamxtv_route(
    req: _ResolveRequest = Depends(resolve_dependency("streamxtv")),
):
    cached = await cache.get(req.key)
    if cached is not None:
        return _cached_answer(cached)
    started = time.time()
    result = await resolve_for_source("streamxtv", req)
    result = _finalize(result, "streamxtv", req.tmdb_id, started)
    await _store_answer(req.key, result)
    return JSONResponse(result)


@app.get("/resolve/torrent")
async def resolve_torrent_route(
    req: _ResolveRequest = Depends(resolve_dependency("torrent")),
):
    cached = await cache.get(req.key)
    if cached is not None:
        return _cached_answer(cached)
    started = time.time()
    result = await resolve_for_source("torrent", req)
    result = _finalize(result, "torrent", req.tmdb_id, started)
    await _store_answer(req.key, result)
    return JSONResponse(result)


@app.get("/stream/proxy")
async def stream_proxy(
    request: Request,
    url: str = Query(..., description="Full CDN URL, given by the resolver"),
    token: str = Query("", description="Shared access token when ACCESS_TOKEN is set"),
    src: str = Query("", description="Stream source: lookmovie, skonflix, sto, watchluna, koddo, streamxtv or torrent"),
):
    """Fetch a playlist or video part for the browser, with the right headers."""
    proxy_token = _require_token(request, token)
    target = url.strip()
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in PROXY_HOSTS:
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
        error_message="The stream server returned HTTP %d.",
    )



@app.get("/api/tmdb/{path:path}")
async def tmdb_proxy(path: str, request: Request):
    """Read-only TMDB passthrough, so the page never needs the API key."""
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="TMDB_API_KEY is not set. Add it to the .env file next to docker-compose.yml.",
        )

    params = _prepare_tmdb_params(request.query_params)
    key = path + "?" + urlencode(sorted(params.items()))
    if key in tmdb_cache:
        return JSONResponse(tmdb_cache[key])

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get("%s/%s" % (TMDB_BASE, path), params=params)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="TMDB did not answer: %s" % exc)

    try:
        data = resp.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="TMDB returned an unexpected answer.")

    if resp.status_code == 200:
        tmdb_cache[key] = data
    return JSONResponse(data, status_code=resp.status_code)


@app.delete("/cache/clear")
async def clear_cache():
    global cache
    if REDIS_URL:
        import redis.asyncio as redis

        r = redis.from_url(REDIS_URL, decode_responses=True)
        keys = await r.keys("syco23:*:resolve:*")
        if keys:
            await r.delete(*keys)
        await r.close()
        cache = RedisCache(REDIS_URL, CACHE_TTL_SECONDS)
    else:
        cache = MemoryCache(CACHE_MAXSIZE, CACHE_TTL_SECONDS)
    return {"status": "cleared"}


# Serve the page from the same origin, so the browser calls this resolver directly.
if PAGE_DIR.exists():
    @app.get("/")
    async def index():
        return FileResponse(str(PAGE_DIR / "index.html"))

    app.mount("/", StaticFiles(directory=str(PAGE_DIR), html=True), name="page")
else:
    log.warning("Page folder not found: %s. Set PAGE_DIR to serve the page.", PAGE_DIR)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
