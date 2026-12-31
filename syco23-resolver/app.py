"""
SYCO23 — LookMovie Stream Resolver
FastAPI backend that resolves LookMovie HLS stream URLs.

Flow (checked against the live v2 API):
1. Search the movie by title with GET lmscript.xyz/v2/movies/search.
2. Ask TMDB for the runtime and IMDb ID of the film.
3. Open lmscript.xyz/v2/movies/view?slug=...&expand=streams,subtitles for the
   chosen result. Check the title, year and duration on the film record.
4. Return the real HLS playlist URLs and subtitles.

LookMovie blocks most hosting networks (Vercel, AWS, Cloudflare). Run this on a
home or office network, or set LOOKMOVIE_PROXY to a proxy that LookMovie allows.
The stream CDN only accepts links from the IP that resolved them, so the same
proxy is used for resolve and stream calls. It also serves the frontend at / so
the page and the resolver share one origin (no CORS, no mixed content).

Caching: Redis when REDIS_URL is set, in-memory TTLCache otherwise.
"""

import asyncio
import os
import re
import time
import json
import hmac
import ipaddress
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
# httpx logs every request URL at INFO, which would put the TMDB key in the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("syco23-resolver")

app = FastAPI(title="SYCO23 LookMovie Resolver", version="3.0.0")

LOOKMOVIE_BASE = os.getenv("LOOKMOVIE_BASE", "https://www.lookmovie2.to").rstrip("/")
LOOKMOVIE_API = os.getenv("LOOKMOVIE_API", "https://lmscript.xyz").rstrip("/")
# Optional HTTP proxy for LookMovie and its CDN: http://user:pass@host:port
LOOKMOVIE_PROXY = os.getenv("LOOKMOVIE_PROXY", "").strip()
# Optional shared token. When set, resolve and stream proxy calls need it.
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BUILD_ID = os.getenv("BUILD_ID", "3.6.2")
# LookMovie sometimes answers HTTP 500/502 for a short time under load. Retry
# those errors inside a total time budget that fits the request time limit.
LOOKMOVIE_RETRY_ATTEMPTS = max(1, int(os.getenv("LOOKMOVIE_RETRY_ATTEMPTS", "6")))
LOOKMOVIE_RETRY_TIMEOUT = float(os.getenv("LOOKMOVIE_RETRY_TIMEOUT", "6"))
LOOKMOVIE_RETRY_DELAY = float(os.getenv("LOOKMOVIE_RETRY_DELAY", "0.3"))
LOOKMOVIE_RETRY_MAX_DELAY = float(os.getenv("LOOKMOVIE_RETRY_MAX_DELAY", "1.5"))
LOOKMOVIE_BUDGET_SECONDS = float(os.getenv("LOOKMOVIE_BUDGET_SECONDS", "20"))
LOOKMOVIE_RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}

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


def _lm_blocked_message() -> str:
    """Explain an HTTP 403: a configured proxy has its own exit IP."""
    if LOOKMOVIE_PROXY:
        return (
            "LookMovie blocked the proxy exit IP (HTTP 403). "
            "Use a proxy with an allowed residential IP, or remove LOOKMOVIE_PROXY "
            "and use a home or office network."
        )
    return (
        "LookMovie blocked this network (HTTP 403). Use a home or office network, "
        "or set LOOKMOVIE_PROXY to a proxy that LookMovie allows."
    )


def _lm_server_trouble_message(status: int) -> str:
    """Explain an HTTP 5xx with the service update from LookMovie's site."""
    return (
        "LookMovie is having a service outage (HTTP %d). "
        "LookMovie's site says: \"Over the past 48 hours, data center outages, "
        "DDoS attacks, and attempted security breaches have caused service instability. "
        "We're working around the clock to restore full functionality.\" "
        "Try again later."
    ) % status


def _lm_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": LOOKMOVIE_BASE,
        "Referer": LOOKMOVIE_BASE + "/",
    }


def _lm_client(timeout: float = 25) -> httpx.AsyncClient:
    """HTTP client for LookMovie and its CDN. Uses LOOKMOVIE_PROXY when it is set."""
    kwargs: Dict[str, Any] = {"follow_redirects": True, "timeout": timeout}
    if LOOKMOVIE_PROXY:
        kwargs["proxy"] = LOOKMOVIE_PROXY
    return httpx.AsyncClient(**kwargs)


def _lm_deadline() -> float:
    """Time limit for all LookMovie API calls in one resolve request."""
    return time.monotonic() + LOOKMOVIE_BUDGET_SECONDS


async def _lm_get(
    client: httpx.AsyncClient,
    url: str,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    deadline: Optional[float] = None,
) -> httpx.Response:
    """GET a LookMovie API URL and retry short server or network failures."""
    last_exc: Optional[httpx.HTTPError] = None
    last_resp: Optional[httpx.Response] = None
    for attempt in range(1, LOOKMOVIE_RETRY_ATTEMPTS + 1):
        timeout = LOOKMOVIE_RETRY_TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1 and attempt > 1:
                break
            timeout = max(0.5, min(timeout, remaining))
        try:
            resp = await client.get(url, params=params, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            last_exc, last_resp = exc, None
            log.warning(
                "LookMovie request error (attempt %d/%d): %s",
                attempt,
                LOOKMOVIE_RETRY_ATTEMPTS,
                exc,
            )
        else:
            last_exc, last_resp = None, resp
            if resp.status_code not in LOOKMOVIE_RETRY_STATUSES:
                return resp
            log.warning(
                "LookMovie returned HTTP %d (attempt %d/%d)",
                resp.status_code,
                attempt,
                LOOKMOVIE_RETRY_ATTEMPTS,
            )
        if attempt >= LOOKMOVIE_RETRY_ATTEMPTS:
            break
        delay = min(
            LOOKMOVIE_RETRY_MAX_DELAY,
            LOOKMOVIE_RETRY_DELAY * (2 ** (attempt - 1)),
        )
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                break
            delay = min(delay, remaining)
        await asyncio.sleep(max(0.0, delay))
    if last_resp is not None:
        return last_resp
    if last_exc is not None:
        raise last_exc
    raise httpx.TimeoutException("LookMovie retry time limit reached")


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
    digits = imdb_id.replace("tt", "", 1)
    for row in results:
        if not row.get("slug"):
            continue
        s = _score(row, want, year)
        if s <= 0:
            continue
        row_imdb = str(row.get("imdb_id") or "")
        if (imdb_id and row_imdb == imdb_id) or (digits and str(row["slug"]).startswith(digits)):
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


def _quality_rank(quality: str) -> int:
    digits = re.sub(r"\D", "", quality or "")
    return int(digits) if digits else 0


def _positive_int(value: Any, default: int = 0) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _stream_payload(
    page: Dict[str, Any],
) -> Tuple[List[Tuple[str, str]], List[Dict[str, str]]]:
    """Sorted stream links and subtitles from a LookMovie movie or episode record."""
    streams = {
        str(k): str(v)
        for k, v in (page.get("streams") or {}).items()
        if v and str(v).startswith(("http://", "https://"))
    }
    ordered = sorted(streams.items(), key=lambda kv: _quality_rank(kv[0]), reverse=True)
    subtitles = []
    for sub in page.get("subtitles") or []:
        if not isinstance(sub, dict):
            continue
        url = str(sub.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        subtitles.append(
            {
                "language": sub.get("language") or sub.get("iso_code") or "",
                "iso_code": sub.get("iso_code") or "",
                "url": url,
                "proxy_url": _proxy_path(url),
            }
        )
    return ordered, subtitles


def _playable_urls(ordered: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    stream_headers = {"User-Agent": USER_AGENT, "Referer": LOOKMOVIE_BASE + "/"}
    return [
        {
            "url": url,
            "proxy_url": _proxy_path(url),
            "quality": quality or "HD",
            "type": "hls",
            "server": "LookMovie",
            "headers": stream_headers,
        }
        for quality, url in ordered
    ]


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
    for sub in result.get("subtitles") or []:
        _allow(sub.get("url", ""))


def _require_token(request: Request, token: str = "") -> str:
    """Check the shared access token. Returns the token to pass on in proxy links."""
    if not ACCESS_TOKEN:
        return ""
    supplied = (request.headers.get("x-access-token") or token or "").strip()
    if not supplied or not hmac.compare_digest(supplied, ACCESS_TOKEN):
        raise HTTPException(
            status_code=401,
            detail="Access token required. Enter the shared token to use the resolver.",
        )
    return supplied


def _proxy_path(target: str, token: str = "") -> str:
    """A path the browser can call on this resolver to read the target."""
    params = {"url": target}
    if token:
        params["token"] = token
    return "/stream/proxy?" + urlencode(params)


def _rewrite_playlist(text: str, base_url: str, token: str = "") -> str:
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
                return match.group(1) + _proxy_path(absolute, token) + match.group(3)

            out.append(re.sub(r'(URI=")([^"]+)(")', repl, line))
            continue
        target = urljoin(base_url, stripped)
        _allow(target)
        out.append(_proxy_path(target, token))
    return "\n".join(out) + "\n"


async def _search(
    client: httpx.AsyncClient,
    title: str,
    media_type: str = "movie",
    deadline: Optional[float] = None,
) -> List[Dict[str, Any]]:
    kind = "shows" if media_type == "tv" else "movies"
    try:
        resp = await _lm_get(
            client,
            "%s/v2/%s/search" % (LOOKMOVIE_API, kind),
            params={"q": title, "perPage": 20},
            headers=_lm_headers(),
            deadline=deadline,
        )
    except httpx.HTTPError as exc:
        raise ResolverError("LookMovie did not answer the search request: %s" % exc) from exc

    if resp.status_code == 403:
        raise ResolverError(_lm_blocked_message())
    if resp.status_code >= 500:
        raise ResolverError(_lm_server_trouble_message(resp.status_code))
    if resp.status_code >= 400:
        raise ResolverError("LookMovie search returned HTTP %d." % resp.status_code)

    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError("LookMovie returned a search answer that is not JSON.") from exc
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        inner = data.get("data") if isinstance(data, dict) else None
        items = inner.get("items") if isinstance(inner, dict) else None
    return items or []


async def _view(
    client: httpx.AsyncClient,
    slug: str,
    media_type: str = "movie",
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Title details. A movie has streams and subtitles; a series has episodes."""
    kind = "shows" if media_type == "tv" else "movies"
    expand = "episodes" if media_type == "tv" else "streams,subtitles,watch-history"
    try:
        resp = await _lm_get(
            client,
            "%s/v2/%s/view" % (LOOKMOVIE_API, kind),
            params={"slug": slug, "expand": expand},
            headers=_lm_headers(),
            deadline=deadline,
        )
    except httpx.HTTPError as exc:
        raise ResolverError("LookMovie did not answer the title page: %s" % exc) from exc

    if resp.status_code == 403:
        raise ResolverError(_lm_blocked_message())
    if resp.status_code >= 500:
        raise ResolverError(_lm_server_trouble_message(resp.status_code))
    if resp.status_code >= 400:
        raise ResolverError("LookMovie title page returned HTTP %d." % resp.status_code)

    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError("LookMovie title page returned an unexpected answer.") from exc
    if not isinstance(data, dict):
        raise ResolverError("LookMovie title page returned an unexpected answer.")
    return data


async def _episode_view(
    client: httpx.AsyncClient,
    episode_id: str,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Episode details plus the real HLS stream links and subtitles."""
    try:
        resp = await _lm_get(
            client,
            "%s/v2/episodes/view" % LOOKMOVIE_API,
            params={"id": episode_id, "expand": "streams,subtitles"},
            headers=_lm_headers(),
            deadline=deadline,
        )
    except httpx.HTTPError as exc:
        raise ResolverError("LookMovie did not answer the episode page: %s" % exc) from exc

    if resp.status_code == 403:
        raise ResolverError(_lm_blocked_message())
    if resp.status_code >= 500:
        raise ResolverError(_lm_server_trouble_message(resp.status_code))
    if resp.status_code >= 400:
        raise ResolverError("LookMovie episode page returned HTTP %d." % resp.status_code)

    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError("LookMovie episode page returned an unexpected answer.") from exc
    if not isinstance(data, dict):
        raise ResolverError("LookMovie episode page returned an unexpected answer.")
    return data


async def _tmdb_search(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str],
    media_type: str = "movie",
) -> str:
    """TMDB ID for a title, when the caller did not send one."""
    if not (TMDB_API_KEY and title):
        return ""
    tv = media_type == "tv"
    key = "tmdb:%s:search:%s|%s" % (media_type, _norm(title), year or "")
    if key in tmdb_cache:
        return str(tmdb_cache[key] or "")
    params = {"api_key": TMDB_API_KEY, "query": title}
    if year:
        params["first_air_date_year" if tv else "year"] = year
    try:
        resp = await client.get("%s/search/%s" % (TMDB_API, media_type), params=params)
        rows = resp.json().get("results") or []
    except (httpx.HTTPError, ValueError):
        rows = []
    found = ""
    want = _norm(title)
    for row in rows:
        if _norm(row.get("name" if tv else "title") or "") == want:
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
        tmdb_id = await _tmdb_search(client, title, year, "movie")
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


async def _tmdb_tv(
    client: httpx.AsyncClient,
    tmdb_id: str,
    title: str = "",
    year: Optional[str] = None,
) -> Dict[str, Any]:
    """Series name, seasons and IMDb ID from TMDB. Empty when it is not available."""
    if not TMDB_API_KEY:
        return {}
    if not tmdb_id.strip().isdigit():
        tmdb_id = await _tmdb_search(client, title, year, "tv")
        if not tmdb_id:
            return {}
    key = "tmdb:tv:" + tmdb_id.strip()
    if key in tmdb_cache:
        return tmdb_cache[key]
    try:
        resp = await client.get(
            "%s/tv/%s" % (TMDB_API, tmdb_id.strip()),
            params={"api_key": TMDB_API_KEY, "append_to_response": "external_ids"},
        )
        data = resp.json() if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        data = {}
    tmdb_cache[key] = data
    return data


async def resolve_movie(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    direct: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    info = await _tmdb_movie(direct or client, tmdb_id, title, year)
    if not title.strip():
        title = str(info.get("title") or "")
    if not year and info.get("release_date"):
        year = str(info["release_date"])[:4] or None
    if not title.strip():
        raise ResolverError("The movie title is missing.")

    deadline = _lm_deadline()
    results = await _search(client, title, deadline=deadline)
    if not results:
        raise ResolverError('LookMovie has no movie for the search "%s".' % title)

    runtime = int(info.get("runtime") or 0)
    imdb_id = str(info.get("imdb_id") or "")
    label = "%s%s" % (title, " (%s)" % year if year else "")

    candidates = _candidates(results, title, year, imdb_id)
    if not candidates:
        raise ResolverError('LookMovie has no film that matches "%s".' % label)

    rejected: List[str] = []
    for match in candidates:
        slug = match["slug"]
        page = await _view(client, slug, deadline=deadline)
        if not _page_matches(page, title, year):
            log.info("Skip %s: page says %r (%s)", slug, page.get("title"), page.get("year"))
            rejected.append(
                'the page says "%s (%s)" instead' % (page.get("title"), page.get("year"))
            )
            continue

        if runtime:
            try:
                minutes = float(page.get("duration") or 0)
            except (TypeError, ValueError):
                minutes = 0.0
            if minutes and abs(minutes - runtime) > max(15, runtime * 0.15):
                log.warning(
                    "Skip %s: stream is %.0f min, TMDB says %d min", slug, minutes, runtime
                )
                rejected.append(
                    "the file runs %s, not %s"
                    % (_minutes_label(minutes), _minutes_label(runtime))
                )
                continue

        ordered, subtitles = _stream_payload(page)
        if not ordered:
            raise ResolverError("LookMovie has no stream for this movie right now.")

        result = {
            "title": page.get("title") or match.get("title") or title,
            "year": page.get("year") or match.get("year"),
            "type": "movie",
            "lookmovie_slug": slug,
            "play_page": "%s/movies/play/%s" % (LOOKMOVIE_BASE, slug),
            "playable_urls": _playable_urls(ordered),
            "subtitles": subtitles,
        }
        _remember(result)
        return result

    if rejected:
        raise ResolverError(
            'LookMovie has no real film for "%s". What it lists does not fit: %s.'
            % (label, "; ".join(rejected))
        )
    raise ResolverError('LookMovie has no close match for "%s".' % label)


async def resolve_tv(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    season: int = 1,
    episode: int = 1,
    direct: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    info = await _tmdb_tv(direct or client, tmdb_id, title, year)
    if not title.strip():
        title = str(info.get("name") or "")
    if not year and info.get("first_air_date"):
        year = str(info["first_air_date"])[:4] or None
    if not title.strip():
        raise ResolverError("The series title is missing.")

    deadline = _lm_deadline()
    results = await _search(client, title, "tv", deadline=deadline)
    if not results:
        raise ResolverError('LookMovie has no series for the search "%s".' % title)

    external = info.get("external_ids") if isinstance(info.get("external_ids"), dict) else {}
    imdb_id = str(external.get("imdb_id") or info.get("imdb_id") or "")
    label = "%s%s" % (title, " (%s)" % year if year else "")

    candidates = _candidates(results, title, year, imdb_id)
    if not candidates:
        raise ResolverError('LookMovie has no series that matches "%s".' % label)

    rejected: List[str] = []
    for match in candidates:
        slug = match["slug"]
        page = await _view(client, slug, "tv", deadline=deadline)
        if not _page_matches(page, title, year):
            log.info("Skip %s: page says %r (%s)", slug, page.get("title"), page.get("year"))
            rejected.append(
                'the page says "%s (%s)" instead' % (page.get("title"), page.get("year"))
            )
            continue

        episodes = [ep for ep in (page.get("episodes") or []) if isinstance(ep, dict)]
        wanted = next(
            (
                ep
                for ep in episodes
                if _positive_int(ep.get("season")) == season
                and _positive_int(ep.get("episode")) == episode
            ),
            None,
        )
        episode_id = _positive_int(wanted.get("id")) if wanted else 0
        if not wanted or not episode_id:
            rejected.append("it has no season %d episode %d" % (season, episode))
            continue

        ep_page = await _episode_view(client, str(episode_id), deadline=deadline)
        ordered, subtitles = _stream_payload(ep_page)
        if not ordered:
            raise ResolverError("LookMovie has no stream for this episode right now.")

        result = {
            "title": page.get("title") or match.get("title") or title,
            "year": page.get("year") or match.get("year"),
            "type": "tv",
            "lookmovie_slug": slug,
            "play_page": "%s/shows/play/%s" % (LOOKMOVIE_BASE, slug),
            "season": season,
            "episode": episode,
            "episode_title": ep_page.get("title") or wanted.get("title") or "",
            "episode_id": episode_id,
            "air_date": ep_page.get("air_date") or wanted.get("air_date"),
            "playable_urls": _playable_urls(ordered),
            "subtitles": subtitles,
        }
        _remember(result)
        return result

    if rejected:
        raise ResolverError(
            'LookMovie has no real series for "%s". What it lists does not fit: %s.'
            % (label, "; ".join(rejected))
        )
    raise ResolverError('LookMovie has no close match for "%s".' % label)


def _cache_key(
    tmdb_id: Optional[str],
    title: str,
    year: Optional[str],
    media_type: str = "movie",
    season: int = 1,
    episode: int = 1,
) -> str:
    if media_type == "tv":
        if tmdb_id:
            return "syco23:lookmovie:resolve:tv:%s:s%de%d" % (tmdb_id, season, episode)
        return "syco23:lookmovie:resolve:tv:%s|%s|s%de%d" % (
            _norm(title), year or "", season, episode
        )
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
        "proxy": bool(LOOKMOVIE_PROXY),
        "auth": bool(ACCESS_TOKEN),
        "page": str(PAGE_DIR) if PAGE_DIR.exists() else None,
    }


@app.get("/resolve/lookmovie")
@app.get("/api")
async def resolve_lookmovie(
    request: Request,
    tmdb_id: str = Query("", description="TMDB ID (movie or series, optional, used for caching)"),
    title: str = Query("", description="Movie or series title, e.g. Fight Club"),
    year: str = Query("", description="Release year, e.g. 1999"),
    type: str = Query("movie", description="media type (movie or tv)"),
    season: str = Query("1", description="Season number (tv only)"),
    episode: str = Query("1", description="Episode number (tv only)"),
    token: str = Query("", description="Shared access token when ACCESS_TOKEN is set"),
):
    _require_token(request, token)
    media_type = type.strip().lower()
    if media_type in ("series", "show"):
        media_type = "tv"
    if media_type not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="Only movies and series are supported")

    if not title.strip():
        raise HTTPException(
            status_code=400,
            detail="Send the title, e.g. /resolve/lookmovie?title=Fight%20Club&year=1999",
        )
    season_no = _positive_int(season, 1)
    episode_no = _positive_int(episode, 1)

    key = _cache_key(tmdb_id, title, year, media_type, season_no, episode_no)
    cached = await cache.get(key)
    if cached is not None:
        cached = dict(cached)
        cached["cached"] = True
        _remember(cached)
        return JSONResponse(cached)

    started = time.time()
    try:
        async with _lm_client(25) as client, httpx.AsyncClient(
            follow_redirects=True, timeout=25
        ) as direct:
            if media_type == "tv":
                result = await resolve_tv(
                    client,
                    title.strip(),
                    year.strip() or None,
                    tmdb_id.strip(),
                    season_no,
                    episode_no,
                    direct,
                )
            else:
                result = await resolve_movie(
                    client, title.strip(), year.strip() or None, tmdb_id.strip(), direct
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
    token: str = Query("", description="Shared access token when ACCESS_TOKEN is set"),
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

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Origin": LOOKMOVIE_BASE,
        "Referer": LOOKMOVIE_BASE + "/",
    }
    byte_range = request.headers.get("range")
    if byte_range:
        headers["Range"] = byte_range

    client = _lm_client(30)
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
        text = _rewrite_playlist(body.decode("utf-8", "replace"), final_url, proxy_token)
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
