"""
SYCO23 — LookMovie Stream Resolver
FastAPI backend that resolves LookMovie (lookmovie2.to) HLS stream URLs.

Flow (checked against the live site):
1. Search the movie by title with /api/v1/movies/do-search/.
2. Open /movies/play/<slug> and read window.movie_storage (id_movie, hash, expires).
3. Ask /api/v1/security/movie-access for the stream URLs.
4. Return the HLS playlist URLs.

LookMovie blocks many hosting networks (Vercel, most clouds). Run this on a
home or office network. It also serves the frontend at / so the page and the
resolver share one origin (no CORS, no mixed content).

Caching: Redis when REDIS_URL is set, in-memory TTLCache otherwise.
"""

import os
import re
import time
import json
import ipaddress
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urljoin, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from cachetools import TTLCache
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("syco23-resolver")

app = FastAPI(title="SYCO23 LookMovie Resolver", version="2.2.0")

LOOKMOVIE_BASE = os.getenv("LOOKMOVIE_BASE", "https://www.lookmovie2.to").rstrip("/")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BUILD_ID = os.getenv("BUILD_ID", "2.2.0")

CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
CACHE_MAXSIZE = int(os.getenv("CACHE_MAXSIZE", "500"))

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
PLAYLIST_LIMIT = 4 * 1024 * 1024

# TMDB proxy: keeps the API key on this machine and gives the page one origin.
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
TMDB_API = "https://api.themoviedb.org/3"
tmdb_cache: TTLCache = TTLCache(maxsize=200, ttl=3600)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class ResolverError(Exception):
    """LookMovie could not give us a stream. The message goes to the page."""


def _headers(referer: str = "") -> Dict[str, str]:
    h = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        h["Referer"] = referer
    return h


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def _score(row: Dict[str, Any], want: str, year: Optional[str]) -> int:
    got = _norm(row.get("title") or "")
    if not got:
        return -1
    if got == want:
        s = 4
    elif got.startswith(want) or want in got:
        s = 3
    elif got in want:
        s = 1
    else:
        return -1
    if year and str(row.get("year") or "").isdigit():
        diff = abs(int(row["year"]) - int(year))
        if diff == 0:
            s += 3
        elif diff == 1:
            s += 1
        else:
            s -= 2
    return s


def _candidates(
    results: List[Dict[str, Any]],
    title: str,
    year: Optional[str],
    imdb_id: str = "",
) -> List[Dict[str, Any]]:
    """Order the search results by fit. A LookMovie slug begins with the IMDb ID."""
    want = _norm(title)
    if not want:
        return []
    ranked = []
    for row in results:
        if not row.get("slug"):
            continue
        s = _score(row, want, year)
        if s <= 0:
            continue
        if imdb_id and str(row["slug"]).startswith(imdb_id):
            s += 10
        ranked.append((s, row))
    ranked.sort(key=lambda x: x[0], reverse=True)
    return [row for _, row in ranked][:3]


def _page_matches(storage: Dict[str, Any], title: str, year: Optional[str]) -> bool:
    """Check the title and year printed on the LookMovie page."""
    page_title = _norm(storage.get("title") or "")
    want = _norm(title)
    if page_title and page_title != want and want not in page_title:
        return False
    got_year = str(storage.get("year") or "")
    if year and got_year.isdigit() and abs(int(got_year) - int(year)) > 1:
        return False
    return True


def _minutes_label(minutes: float) -> str:
    total = int(round(minutes))
    return "%d h %02d min" % (total // 60, total % 60)


def _public_host(host: str) -> bool:
    """Refuse IP addresses and bare names, so the proxy cannot reach local hosts."""
    if "." not in host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


def _allow(url: str) -> None:
    """Remember a CDN host from a resolve, so the proxy may fetch it."""
    host = (urlparse(url).hostname or "").lower()
    if host and _public_host(host):
        PROXY_HOSTS.add(host)


def _remember(result: Dict[str, Any]) -> None:
    """Allow the hosts of a resolve result, so a cached answer still plays."""
    for item in result.get("playable_urls") or []:
        _allow(item.get("url", ""))


def _proxy_path(target: str) -> str:
    """A path the browser can call on this resolver to read the target."""
    return "/stream/proxy?" + urlencode({"url": target})


def _rewrite_playlist(text: str, base_url: str) -> str:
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
                return match.group(1) + _proxy_path(absolute) + match.group(3)

            out.append(re.sub(r'(URI=")([^"]+)(")', repl, line))
            continue
        target = urljoin(base_url, stripped)
        _allow(target)
        out.append(_proxy_path(target))
    return "\n".join(out) + "\n"


async def _search(client: httpx.AsyncClient, title: str) -> List[Dict[str, Any]]:
    try:
        resp = await client.get(
            f"{LOOKMOVIE_BASE}/api/v1/movies/do-search/",
            params={"q": title},
            headers={**_headers(f"{LOOKMOVIE_BASE}/movies"), "X-Requested-With": "XMLHttpRequest"},
        )
    except httpx.HTTPError as exc:
        raise ResolverError("LookMovie did not answer the search request: %s" % exc) from exc

    if resp.status_code == 403:
        raise ResolverError(
            "LookMovie blocked this network (HTTP 403). LookMovie allows home and office "
            "networks, but blocks most server networks such as Vercel."
        )
    if resp.status_code >= 400:
        raise ResolverError("LookMovie search returned HTTP %d." % resp.status_code)

    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError("LookMovie returned a search page that is not JSON.") from exc
    return data.get("result") or []


async def _play_page(client: httpx.AsyncClient, slug: str) -> str:
    url = "%s/movies/play/%s" % (LOOKMOVIE_BASE, slug)
    try:
        resp = await client.get(url, headers=_headers("%s/movies" % LOOKMOVIE_BASE))
    except httpx.HTTPError as exc:
        raise ResolverError("LookMovie did not answer the play page: %s" % exc) from exc

    if resp.status_code == 403:
        raise ResolverError(
            "LookMovie blocked this network (HTTP 403). Run the resolver on a home or "
            "office network, where LookMovie answers normally."
        )
    if resp.status_code >= 400:
        raise ResolverError("LookMovie play page returned HTTP %d." % resp.status_code)
    return resp.text


def _movie_storage(html: str) -> Dict[str, Any]:
    match = re.search(r"movie_storage'\]\s*=\s*\{(.*?)\};", html, re.S)
    if not match:
        raise ResolverError("LookMovie sent a play page without stream details.")
    blob = match.group(1)

    def field(pattern: str, text: str) -> Optional[str]:
        m = re.search(pattern, blob)
        return m.group(1) if m else None

    value = {
        "id_movie": field(r"id_movie:\s*(\d+)", blob),
        "hash": field(r'hash:\s*"([^"]+)"', blob),
        "expires": field(r"expires:\s*(\d+)", blob),
        "title": field(r"title:\s*'([^']*)'", blob),
        "year": field(r"year:\s*'([^']*)'", blob),
    }
    if not value["id_movie"] or not value["hash"] or not value["expires"]:
        raise ResolverError("LookMovie play page has no stream token. Try again.")
    return value


async def _streams(client: httpx.AsyncClient, slug: str, storage: Dict[str, Any]) -> Dict[str, Any]:
    play_url = "%s/movies/play/%s" % (LOOKMOVIE_BASE, slug)
    api = "%s/api/v1/security/movie-access" % LOOKMOVIE_BASE
    try:
        resp = await client.get(
            api,
            params={
                "id_movie": storage["id_movie"],
                "hash": storage["hash"],
                "expires": storage["expires"],
            },
            headers={**_headers(play_url), "X-Requested-With": "XMLHttpRequest"},
        )
    except httpx.HTTPError as exc:
        raise ResolverError("LookMovie did not answer the stream request: %s" % exc) from exc

    if resp.status_code == 403:
        raise ResolverError(
            "LookMovie blocked this network (HTTP 403). Run the resolver on a home or "
            "office network."
        )
    if resp.status_code >= 400:
        raise ResolverError("LookMovie stream API returned HTTP %d." % resp.status_code)

    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError("LookMovie stream API returned an unexpected answer.") from exc

    if not data.get("success"):
        reason = data.get("reason") or data.get("error") or "no reason given"
        if str(reason).upper() == "EXPIRED":
            raise ResolverError(
                "LookMovie says this stream link expired. Press Play again to get a new link."
            )
        raise ResolverError("LookMovie refused the stream: %s." % reason)

    streams = {k: v for k, v in (data.get("streams") or {}).items() if v}
    if not streams:
        raise ResolverError("LookMovie has no stream for this movie right now.")
    return {"streams": streams, "subtitles": data.get("subtitles") or []}


async def _tmdb_search(client: httpx.AsyncClient, title: str, year: Optional[str]) -> str:
    """TMDB ID for a title, when the caller did not send one."""
    if not (TMDB_API_KEY and title):
        return ""
    key = "tmdb:search:%s|%s" % (_norm(title), year or "")
    if key in tmdb_cache:
        return str(tmdb_cache[key] or "")
    params = {"api_key": TMDB_API_KEY, "query": title}
    if year:
        params["year"] = year
    try:
        resp = await client.get("%s/search/movie" % TMDB_API, params=params)
        rows = resp.json().get("results") or []
    except (httpx.HTTPError, ValueError):
        rows = []
    found = ""
    for row in rows:
        if _norm(row.get("title") or "") == _norm(title):
            found = str(row.get("id") or "")
            break
    tmdb_cache[key] = found
    return found


async def _tmdb_movie(
    client: httpx.AsyncClient,
    tmdb_id: str,
    title: str = "",
    year: Optional[str] = None,
) -> Dict[str, Any]:
    """Title, runtime and IMDb ID from TMDB. Empty when it is not available."""
    if not TMDB_API_KEY:
        return {}
    if not tmdb_id.strip().isdigit():
        tmdb_id = await _tmdb_search(client, title, year)
        if not tmdb_id:
            return {}
    key = "tmdb:" + tmdb_id.strip()
    if key in tmdb_cache:
        return tmdb_cache[key]
    try:
        resp = await client.get(
            "%s/movie/%s" % (TMDB_API, tmdb_id.strip()),
            params={"api_key": TMDB_API_KEY},
        )
        data = resp.json() if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        data = {}
    tmdb_cache[key] = data
    return data


async def _stream_minutes(client: httpx.AsyncClient, url: str, referer: str) -> Optional[float]:
    """Length of the video in minutes, read from its playlist."""
    try:
        resp = await client.get(url, headers=_headers(referer))
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    seconds = sum(float(x) for x in re.findall(r"#EXTINF:([0-9.]+)", resp.text))
    return seconds / 60 if seconds else None


async def resolve_movie(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
) -> Dict[str, Any]:
    results = await _search(client, title)
    if not results:
        raise ResolverError('LookMovie has no movie for the search "%s".' % title)

    info = await _tmdb_movie(client, tmdb_id, title, year)
    runtime = int(info.get("runtime") or 0)
    imdb_id = str(info.get("imdb_id") or "").replace("tt", "", 1)
    label = "%s%s" % (title, " (%s)" % year if year else "")

    candidates = _candidates(results, title, year, imdb_id)
    if not candidates:
        raise ResolverError('LookMovie has no film that matches "%s".' % label)

    rejected: List[str] = []
    for match in candidates:
        slug = match["slug"]
        html = await _play_page(client, slug)
        storage = _movie_storage(html)

        if not _page_matches(storage, title, year):
            log.info("Skip %s: page says %r (%s)", slug, storage.get("title"), storage.get("year"))
            rejected.append(
                'the page says "%s (%s)" instead' % (storage.get("title"), storage.get("year"))
            )
            continue

        payload = await _streams(client, slug, storage)
        referer = "%s/movies/play/%s" % (LOOKMOVIE_BASE, slug)

        if runtime:
            best_key = max(
                payload["streams"], key=lambda k: int(re.sub(r"\D", "", k) or 0)
            )
            minutes = await _stream_minutes(client, payload["streams"][best_key], referer)
            if minutes and abs(minutes - runtime) > max(15, runtime * 0.15):
                log.warning(
                    "Skip %s: stream is %.0f min, TMDB says %d min", slug, minutes, runtime
                )
                rejected.append(
                    "the file runs %s, not %s"
                    % (_minutes_label(minutes), _minutes_label(runtime))
                )
                continue

        ordered = sorted(
            payload["streams"].items(),
            key=lambda kv: int(re.sub(r"\D", "", kv[0]) or 0),
            reverse=True,
        )

        result = {
            "title": match.get("title") or title,
            "year": match.get("year"),
            "lookmovie_slug": slug,
            "play_page": referer,
            "playable_urls": [
                {
                    "url": url,
                    "quality": key or "HD",
                    "type": "hls",
                    "server": "LookMovie",
                    "headers": {"Referer": referer, "User-Agent": USER_AGENT},
                    "proxy_url": _proxy_path(url),
                }
                for key, url in ordered
            ],
        }
        _remember(result)
        return result

    if rejected:
        raise ResolverError(
            'LookMovie has no real film for "%s". What it lists does not fit: %s.'
            % (label, "; ".join(rejected))
        )
    raise ResolverError('LookMovie has no close match for "%s".' % label)


def _cache_key(tmdb_id: Optional[str], title: str, year: Optional[str]) -> str:
    if tmdb_id:
        return "syco23:lookmovie:resolve:%s" % tmdb_id
    return "syco23:lookmovie:resolve:%s|%s" % (_norm(title), year or "")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "syco23-lookmovie-resolver",
        "cache": "redis" if REDIS_URL else "memory",
        "version": BUILD_ID,
        "tmdb": bool(TMDB_API_KEY),
        "page": str(PAGE_DIR) if PAGE_DIR.exists() else None,
    }


@app.get("/resolve/lookmovie")
@app.get("/api")
async def resolve_lookmovie(
    tmdb_id: str = Query("", description="TMDB movie ID (optional, used for caching)"),
    title: str = Query("", description="Movie title, e.g. Fight Club"),
    year: str = Query("", description="Release year, e.g. 1999"),
    type: str = Query("movie", description="media type (movie or tv)"),
):
    if type != "movie":
        raise HTTPException(status_code=400, detail="Only movies are supported")

    if not title.strip():
        raise HTTPException(
            status_code=400,
            detail="Send the movie title, e.g. /resolve/lookmovie?title=Fight%20Club&year=1999",
        )

    key = _cache_key(tmdb_id, title, year)
    cached = await cache.get(key)
    if cached is not None:
        cached = dict(cached)
        cached["cached"] = True
        _remember(cached)
        return JSONResponse(cached)

    started = time.time()
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
            result = await resolve_movie(
                client, title.strip(), year.strip() or None, tmdb_id.strip()
            )
    except ResolverError as exc:
        log.warning("Resolve failed for %r (%s): %s", title, year, exc)
        raise HTTPException(status_code=404, detail=str(exc))

    result.update(
        {
            "status": "success",
            "tmdb_id": tmdb_id or None,
            "cached_at": int(time.time()),
            "ttl_seconds": CACHE_TTL_SECONDS,
            "took_ms": int((time.time() - started) * 1000),
        }
    )
    try:
        await cache.set(key, result, CACHE_TTL_SECONDS)
    except Exception as exc:  # cache problems must not block playback
        log.warning("Cache write failed: %s", exc)

    return JSONResponse(result)


@app.get("/stream/proxy")
async def stream_proxy(
    request: Request,
    url: str = Query(..., description="Full CDN URL, given by the resolver"),
):
    """Fetch a playlist or video part for the browser, with the right headers."""
    target = url.strip()
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in PROXY_HOSTS:
        raise HTTPException(
            status_code=403,
            detail="The resolver does not know this stream link. Press Play again to get a new one.",
        )

    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    byte_range = request.headers.get("range")
    if byte_range:
        headers["Range"] = byte_range

    client = httpx.AsyncClient(follow_redirects=True, timeout=30)
    try:
        upstream = await client.send(
            client.build_request("GET", target, headers=headers), stream=True
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail="The stream server did not answer: %s" % exc)

    if upstream.status_code >= 400:
        code = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail="The stream server returned HTTP %d." % code)

    final_url = str(upstream.url)
    content_type = upstream.headers.get("content-type", "").lower()
    playlist = urlparse(final_url).path.lower().endswith(".m3u8") or "mpegurl" in content_type

    if playlist:
        try:
            body = await upstream.aread()
        finally:
            await upstream.aclose()
            await client.aclose()
        if len(body) > PLAYLIST_LIMIT:
            raise HTTPException(status_code=502, detail="The stream playlist is too large.")
        text = _rewrite_playlist(body.decode("utf-8", "replace"), final_url)
        return Response(
            content=text,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    # Send video parts as they arrive, so a big file never sits in memory.
    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    out_headers = {"Cache-Control": "no-store", "Accept-Ranges": "bytes"}
    for name in ("content-range", "content-length"):
        if name in upstream.headers:
            out_headers[name] = upstream.headers[name]
    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
        headers=out_headers,
    )


@app.get("/api/tmdb/{path:path}")
async def tmdb_proxy(path: str, request: Request):
    """Read-only TMDB passthrough, so the page never needs the API key."""
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="TMDB_API_KEY is not set. Add it to the .env file next to docker-compose.yml.",
        )

    params = dict(request.query_params)
    params["api_key"] = TMDB_API_KEY
    key = path + "?" + urlencode(sorted(params.items()))
    if key in tmdb_cache:
        return JSONResponse(tmdb_cache[key])

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get("%s/%s" % (TMDB_API, path), params=params)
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
        keys = await r.keys("syco23:lookmovie:resolve:*")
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
