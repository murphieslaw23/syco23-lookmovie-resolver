"""
SYCO23 — LookMovie Stream Resolver (Vercel function)

Vercel entrypoint for the LookMovie HLS resolver. Same resolution logic as
syco23-resolver/app.py, without the Redis backend: Vercel functions are
stateless, so an in-memory TTL cache is used.

Routes:
- GET /api/health
- GET /api/tmdb/{path}                  TMDB proxy, keeps the API key on the server
- GET /api/resolve/lookmovie?tmdb_id=550&type=movie
- GET /api?tmdb_id=550&type=movie       same handler, used by the frontend
"""

import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from cachetools import TTLCache
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("syco23-resolver")

app = FastAPI(title="SYCO23 LookMovie Resolver", version="1.3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

LOOKMOVIE_BASE = "https://www.lookmovie2.to"
TMDB_BASE = "https://api.themoviedb.org/3"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")

# HLS manifests rotate fast, so the cache TTL stays short.
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
CACHE_MAXSIZE = int(os.getenv("CACHE_MAXSIZE", "500"))

_cache: TTLCache = TTLCache(maxsize=CACHE_MAXSIZE, ttl=CACHE_TTL_SECONDS)

HLS_RE = re.compile(r'https?://[^"\']+\.m3u8[^"\']*', re.IGNORECASE)


class ResolverError(Exception):
    pass


async def fetch_html(client: httpx.AsyncClient, url: str) -> str:
    resp = await client.get(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": LOOKMOVIE_BASE,
        },
        follow_redirects=True,
        timeout=20,
    )
    if resp.status_code >= 400:
        raise ResolverError(f"LookMovie returned HTTP {resp.status_code}")
    return resp.text


def extract_hls_urls(html: str, page_url: str) -> List[str]:
    """Extract candidate HLS manifest URLs from LookMovie page HTML."""
    urls: List[str] = []

    for m in HLS_RE.finditer(html):
        urls.append(urljoin(page_url, m.group(0)))

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["source", "video", "iframe"]):
        src = tag.get("src") or tag.get("data-src")
        if src and ".m3u8" in src.lower():
            urls.append(urljoin(page_url, src))

    seen = set()
    deduped: List[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            deduped.append(u)
    return deduped


def normalize_quality(url: str) -> str:
    low = url.lower()
    if "1080" in low or "fhd" in low:
        return "1080p"
    if "720" in low or "hd" in low:
        return "720p"
    if "480" in low or "sd" in low:
        return "480p"
    return "HD"


def build_cache_key(tmdb_id: str) -> str:
    return f"syco23:lookmovie:resolve:{tmdb_id}"


@app.get("/api/tmdb/{path:path}")
async def tmdb_proxy(path: str, request: Request) -> Any:
    """Forward TMDB requests so the browser never sees the API key."""
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="TMDB_API_KEY is not set for this deployment",
        )

    params = dict(request.query_params)
    params.pop("api_key", None)
    params["api_key"] = TMDB_API_KEY

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(f"{TMDB_BASE}/{path}", params=params, timeout=20)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="TMDB request failed") from exc

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail="TMDB request failed")
    return JSONResponse(resp.json())


@app.get("/api/health")
@app.get("/api")
@app.get("/api/resolve/lookmovie")
async def health_or_resolve(
    tmdb_id: Optional[str] = Query(None, description="TMDB movie ID"),
    type: str = Query("movie", description="media type (movie only)"),
) -> Any:
    # Without a tmdb_id this is a health check, so one function covers both paths.
    if not tmdb_id:
        return {"status": "ok", "service": "syco23-lookmovie-resolver", "cache": "memory"}

    if type != "movie":
        raise HTTPException(status_code=400, detail="Only movies are supported")

    key = build_cache_key(tmdb_id)

    cached = _cache.get(key)
    if cached is not None:
        log.debug("Cache hit for tmdb_id=%s", tmdb_id)
        return JSONResponse(cached)

    candidate_urls = [
        f"{LOOKMOVIE_BASE}/movies/play/{tmdb_id}-0",
        f"{LOOKMOVIE_BASE}/movies/play/{tmdb_id}",
    ]

    headers_out = {
        "Referer": LOOKMOVIE_BASE,
        "User-Agent": USER_AGENT,
    }

    result: Optional[Dict[str, Any]] = None
    last_error: Optional[Exception] = None

    async with httpx.AsyncClient() as client:
        for url in candidate_urls:
            try:
                html = await fetch_html(client, url)
                hls_urls = extract_hls_urls(html, url)
                if hls_urls:
                    result = {
                        "status": "success",
                        "tmdb_id": tmdb_id,
                        "playable_urls": [
                            {
                                "url": u,
                                "quality": normalize_quality(u),
                                "type": "hls",
                                "headers": headers_out,
                                "server": "LookMovie",
                            }
                            for u in hls_urls
                        ],
                        "cached_at": int(time.time()),
                        "ttl_seconds": CACHE_TTL_SECONDS,
                    }
                    break
            except (ResolverError, httpx.HTTPError) as exc:
                last_error = exc
                log.warning("Resolver attempt failed for %s: %s", url, exc)
                continue

    if result is None:
        message = str(last_error) if last_error else "unknown"
        if "403" in message:
            detail = (
                "LookMovie blocked this server (HTTP 403). LookMovie only answers "
                "networks it allows, and Vercel's network is not one of them. "
                "Playback cannot work from this deployment."
            )
        else:
            detail = f"No LookMovie stream found for TMDB ID {tmdb_id}. Last error: {message}"
        raise HTTPException(status_code=404, detail=detail)

    _cache[key] = result
    return JSONResponse(result)
