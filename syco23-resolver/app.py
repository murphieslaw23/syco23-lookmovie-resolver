
"""
SYCO23 — LookMovie Stream Resolver
FastAPI backend that resolves LookMovie (lookmovie2.to) HLS stream URLs from a TMDB ID.

Caching layer:
- Redis is used when REDIS_URL is set (production).
- In-memory TTLCache is the zero-config fallback (development / single instance).
- Resolved streams are cached by TMDB ID so repeated lookups don't re-scrape LookMovie.
- HLS manifests are short-lived, so cache TTL is short (default 5 minutes).
"""

import os
import re
import logging
import time
from typing import List, Optional, Dict, Any

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from cachetools import TTLCache

load_dotenv()

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("syco23-resolver")

app = FastAPI(title="SYCO23 LookMovie Resolver", version="1.1.0")

LOOKMOVIE_BASE = "https://www.lookmovie2.to"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")

# Cache TTL for resolved streams (seconds). HLS manifests rotate fast.
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
# Max number of cached entries in the in-memory fallback.
CACHE_MAXSIZE = int(os.getenv("CACHE_MAXSIZE", "500"))

# ---------------------------------------------------------------------------
# Cache backend
# ---------------------------------------------------------------------------

class CacheBackend:
    """Abstract cache: get/set resolved stream payloads keyed by tmdb_id."""

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        raise NotImplementedError


class MemoryCache(CacheBackend):
    """Zero-dependency in-memory TTL cache. Safe for single-process deployments."""

    def __init__(self, maxsize: int, ttl: int):
        self._cache = TTLCache(maxsize=maxsize, ttl=ttl)

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        return self._cache.get(key)

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        self._cache[key] = value


class RedisCache(CacheBackend):
    """Redis-backed cache for multi-instance deployments."""

    def __init__(self, redis_url: str, ttl: int):
        import redis.asyncio as redis
        self._redis = redis.from_url(redis_url, decode_responses=True)
        self._ttl = ttl

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        import json
        raw = await self._redis.get(key)
        if raw is None:
            return None
        return json.loads(raw)

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        import json
        await self._redis.setex(key, ttl, json(value))


# Select cache backend
REDIS_URL = os.getenv("REDIS_URL", "")
if REDIS_URL:
    cache: CacheBackend = RedisCache(REDIS_URL, CACHE_TTL_SECONDS)
    log.info("Using Redis cache at %s", REDIS_URL)
else:
    cache = MemoryCache(CACHE_MAXSIZE, CACHE_TTL_SECONDS)
    log.info("Using in-memory cache (maxsize=%d, ttl=%ds)", CACHE_MAXSIZE, CACHE_TTL_SECONDS)


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------

HLS_RE = re.compile(r'https?://[^"\']+\.m3u8[^"\']*', re.IGNORECASE)


class ResolverError(Exception):
    pass


async def fetch_html(client: httpx.AsyncClient, url: str) -> str:
    from urllib.parse import urljoin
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
    from urllib.parse import urljoin
    urls: List[str] = []

    for m in HLS_RE.finditer(html):
        urls.append(urljoin(page_url, m.group(0)))

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["source", "video", "iframe"]):
        src = tag.get("src") or tag.get("data-src")
        if src and (".m3u8" in src.lower()):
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


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "syco23-lookmovie-resolver",
        "cache": "redis" if REDIS_URL else "memory",
    }


@app.get("/resolve/lookmovie")
async def resolve_lookmovie(
    tmdb_id: str = Query(..., description="TMDB movie ID"),
    type: str = Query("movie", description="media type (movie or tv)"),
):
    if type != "movie":
        raise HTTPException(status_code=400, detail="Only movies are supported")

    key = build_cache_key(tmdb_id)

    # 1) Check cache first
    cached = await cache.get(key)
    if cached is not None:
        log.debug("Cache hit for tmdb_id=%s", tmdb_id)
        return JSONResponse(cached)

    # 2) Cache miss — resolve from LookMovie
    candidate_urls = [
        f"{LOOKMOVIE_BASE}/movies/play/{tmdb_id}-0",
        f"{LOOKMOVIE_BASE}/movies/play/{tmdb_id}",
    ]

    headers_out = {
        "Referer": LOOKMOVIE_BASE,
        "User-Agent": USER_AGENT,
    }

    result = None
    last_error = None

    async with httpx.AsyncClient() as client:
        for url in candidate_urls:
            try:
                html = await fetch_html(client, url)
                hls_urls = extract_hls_urls(html, url)
                if hls_urls:
                    playable = [
                        {
                            "url": u,
                            "quality": normalize_quality(u),
                            "type": "hls",
                            "headers": headers_out,
                            "server": "LookMovie",
                        }
                        for u in hls_urls
                    ]
                    result = {
                        "status": "success",
                        "tmdb_id": tmdb_id,
                        "playable_urls": playable,
                        "cached_at": int(time.time()),
                        "ttl_seconds": CACHE_TTL_SECONDS,
                    }
                    break
            except ResolverError as exc:
                last_error = exc
                log.warning("Resolver attempt failed for %s: %s", url, exc)
                continue

    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No LookMovie stream found for TMDB ID {tmdb_id}. "
                   f"Last error: {str(last_error) if last_error else 'unknown'}",
        )

    # 3) Write to cache
    try:
        await cache.set(key, result, CACHE_TTL_SECONDS)
        log.debug("Cached result for tmdb_id=%s (ttl=%ds)", tmdb_id, CACHE_TTL_SECONDS)
    except Exception as exc:
        # Cache write failure must not block the response
        log.warning("Cache write failed for tmdb_id=%s: %s", tmdb_id, exc)

    return JSONResponse(result)


@app.delete("/cache/clear")
async def clear_cache():
    """Admin endpoint: flush all cached resolutions."""
    # For memory cache we can't easily iterate; for redis we can flush the prefix.
    # Simplest safe action: recreate the cache backend (drops in-memory entries).
    global cache
    if REDIS_URL:
        import redis.asyncio as redis
        import json
        r = redis.from_url(REDIS_URL, decode_responses=True)
        keys = await r.keys("syco23:lookmovie:resolve:*")
        if keys:
            await r.delete(*keys)
        await r.close()
        cache = RedisCache(REDIS_URL, CACHE_TTL_SECONDS)
    else:
        cache = MemoryCache(CACHE_MAXSIZE, CACHE_TTL_SECONDS)
    return {"status": "cleared"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
