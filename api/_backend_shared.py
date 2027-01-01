"""
CINEWIRE — shared FastAPI backend helpers.

Both backends import this module:
- api/index.py (Vercel function)
- syco23-resolver/app.py (local FastAPI app, Docker)

It owns the source policy table, the FastAPI resolve-query dependency,
access-token check, resolver dispatch, stream proxy transport, TMDB query
prep, health payload and answer shaping. Cache code and proxy authorization
stay in each backend.
"""

import hmac
import logging
import os
import re
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from _resolvers import (
    LOOKMOVIE_PROXY,
    TMDB_API_KEY,
    USER_AGENT,
    ResolverError,
    _attach_proxy_urls,
    _cache_key,
    _lm_client,
    _positive_int,
    _public_host,
    _srt_to_vtt,
    _tmdb_language,
    _upstream_referer,
    resolve_cine,
    resolve_movie,
    resolve_skonflix,
    resolve_sto,
    resolve_streamxtv,
    resolve_torrent,
    resolve_tv,
)

log = logging.getLogger("syco23-resolver")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
PLAYLIST_LIMIT = 4 * 1024 * 1024
URI_ATTR_RE = re.compile(r'(URI=")([^"]+)(")')


def _rewrite_playlist(
    text: str,
    base_url: str,
    proxy_path: Callable[[str], str],
    on_absolute: Optional[Callable[[str], None]] = None,
) -> str:
    """Point every playlist link at the backend proxy, so the browser never calls the CDN."""
    def link(target: str) -> str:
        absolute = urljoin(base_url, target)
        if on_absolute is not None:
            on_absolute(absolute)
        return proxy_path(absolute)

    out: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        if stripped.startswith("#"):
            out.append(URI_ATTR_RE.sub(lambda m: m.group(1) + link(m.group(2)) + m.group(3), line))
            continue
        out.append(link(stripped))
    return "\n".join(out) + "\n"

# Per-source query defaults and validation rules. Both backends read this table
# for their FastAPI Query defaults and for request validation.
SOURCE_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "lookmovie": {"type": "movie", "lang": "en", "validate_year": False},
    "skonflix": {"type": "movie", "lang": "en"},
    "sto": {
        "type": "tv",
        "lang": "de",
        "tv_only": True,
        "tv_only_detail": "s.to only has series. Switch to Series mode.",
        "year_example": "2017",
    },
    "watchluna": {"type": "movie", "lang": "en"},
    "koddo": {"type": "movie", "lang": "de"},
    "streamxtv": {"type": "movie", "lang": "en"},
    "torrent": {"type": "movie", "lang": "en"},
}


class _ResolveRequest(NamedTuple):
    tmdb_id: str
    title: str
    year: Optional[str]
    media_type: str
    season: int
    episode: int
    lang_code: str
    key: str


def _parse_resolve_request(
    *,
    source: str,
    tmdb_id: str,
    title: str,
    year: str,
    media_type: str,
    season: str,
    episode: str,
    lang: str,
) -> _ResolveRequest:
    """Validate resolve query values for a source and build the cache key."""
    profile = SOURCE_DEFAULTS[source]
    media = (media_type or "").strip().lower()
    if media in ("series", "show"):
        media = "tv"
    if profile.get("tv_only"):
        if media != "tv":
            raise HTTPException(status_code=400, detail=profile["tv_only_detail"])
    elif media not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="Only movies and series are supported")
    tmdb = (tmdb_id or "").strip()
    title_text = (title or "").strip()
    if not (tmdb or title_text):
        raise HTTPException(status_code=400, detail="Send a tmdb_id or a title")
    year_text = (year or "").strip()
    if profile.get("validate_year", True) and year_text and not year_text.isdigit():
        raise HTTPException(
            status_code=400,
            detail="year must be a number, e.g. %s" % profile.get("year_example", "1999"),
        )
    season_no = _positive_int(season, 1)
    episode_no = _positive_int(episode, 1)
    lang_code = (lang or "").strip().lower() or profile["lang"]
    key = _cache_key(
        tmdb, title_text, year_text, media, season_no, episode_no, source, lang_code
    )
    return _ResolveRequest(
        tmdb_id=tmdb,
        title=title_text,
        year=year_text or None,
        media_type=media,
        season=season_no,
        episode=episode_no,
        lang_code=lang_code,
        key=key,
    )


def _require_token(request: Any, token: str = "") -> str:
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


def resolve_dependency(source: str) -> Callable[..., _ResolveRequest]:
    """Build the FastAPI dependency for one source's resolve route."""
    profile = SOURCE_DEFAULTS[source]

    def dependency(
        request: Request,
        tmdb_id: str = Query("", description="TMDB ID (movie or series, optional, used for caching)"),
        title: str = Query("", description="Movie or series title"),
        year: str = Query("", description="Release year"),
        type: str = Query(profile["type"], description="media type: movie or tv"),
        season: str = Query("1", description="Season number (tv only)"),
        episode: str = Query("1", description="Episode number (tv only)"),
        lang: str = Query(profile["lang"], description="Content language: en or de"),
        token: str = Query("", description="Shared access token when ACCESS_TOKEN is set"),
    ) -> _ResolveRequest:
        _require_token(request, token)
        return _parse_resolve_request(
            source=source,
            tmdb_id=tmdb_id,
            title=title,
            year=year,
            media_type=type,
            season=season,
            episode=episode,
            lang=lang,
        )

    return dependency


def _resolve_error(
    source: str, title: str, year: Optional[str], exc: ResolverError
) -> HTTPException:
    """Log a resolver failure and return the HTTP error for the page."""
    log.warning("%s resolve failed for %r (%s): %s", source, title, year, exc)
    return HTTPException(status_code=404, detail=str(exc))


async def resolve_for_source(source: str, req: _ResolveRequest) -> Dict[str, Any]:
    """Open the source clients, call its resolver, and turn failures into HTTP errors."""
    try:
        if source == "lookmovie":
            async with _lm_client(25) as client, httpx.AsyncClient(
                follow_redirects=True, timeout=25
            ) as direct:
                if req.media_type == "tv":
                    return await resolve_tv(
                        client,
                        req.title,
                        req.year,
                        req.tmdb_id,
                        req.season,
                        req.episode,
                        direct,
                        _tmdb_language(req.lang_code),
                    )
                return await resolve_movie(
                    client,
                    req.title,
                    req.year,
                    req.tmdb_id,
                    direct,
                    _tmdb_language(req.lang_code),
                )
        async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client, httpx.AsyncClient(
            follow_redirects=True, timeout=25
        ) as direct:
            if source == "skonflix":
                return await resolve_skonflix(
                    client,
                    req.title,
                    req.year,
                    req.tmdb_id,
                    req.season,
                    req.episode,
                    req.media_type,
                    direct,
                    _tmdb_language(req.lang_code),
                )
            if source == "sto":
                return await resolve_sto(
                    client,
                    req.title,
                    req.year,
                    req.tmdb_id,
                    req.season,
                    req.episode,
                    req.lang_code,
                    direct,
                )
            if source == "streamxtv":
                return await resolve_streamxtv(
                    client,
                    req.title,
                    req.year,
                    req.tmdb_id,
                    req.season,
                    req.episode,
                    req.media_type,
                    req.lang_code,
                    direct,
                )
            if source == "torrent":
                return await resolve_torrent(
                    client,
                    req.title,
                    req.year,
                    req.tmdb_id,
                    req.season,
                    req.episode,
                    req.media_type,
                    req.lang_code,
                    direct,
                )
            if source in ("watchluna", "koddo"):
                return await resolve_cine(
                    client,
                    req.title,
                    req.year,
                    req.tmdb_id,
                    req.season,
                    req.episode,
                    req.media_type,
                    source,
                    req.lang_code,
                    direct,
                )
            raise ValueError("Unknown source: %s" % source)
    except ResolverError as exc:
        raise _resolve_error(source, req.title, req.year, exc) from exc


async def _send_stream_request(
    client: httpx.AsyncClient,
    target: str,
    headers: Dict[str, str],
    *,
    reject_private_redirect: bool = True,
    max_redirects: int = 5,
) -> httpx.Response:
    """Fetch a stream while validating each redirect before requesting it.

    Automatic redirects are disabled because validating only the final URL is
    too late: the redirect destination has already been contacted.
    """
    if max_redirects < 0:
        raise ValueError("max_redirects must be zero or greater")

    current_url = target
    for redirect_count in range(max_redirects + 1):
        try:
            parsed = urlparse(current_url)
            host = (parsed.hostname or "").lower().rstrip(".")
            # Accessing .port also validates an explicit port number.
            _ = parsed.port
        except ValueError as exc:
            raise HTTPException(
                status_code=502,
                detail="The stream server returned an invalid redirect URL.",
            ) from exc
        if (
            parsed.scheme not in ("http", "https")
            or not host
            or parsed.username
            or parsed.password
        ):
            raise HTTPException(
                status_code=502,
                detail="The stream server returned an invalid redirect URL.",
            )
        if reject_private_redirect and not _public_host(host):
            raise HTTPException(
                status_code=502,
                detail="The stream server redirected to a local host.",
            )

        request = client.build_request("GET", current_url, headers=headers)
        response = await client.send(request, stream=True, follow_redirects=False)
        if response.status_code not in (301, 302, 303, 307, 308):
            return response

        location = response.headers.get("location")
        await response.aclose()
        if not location:
            raise HTTPException(
                status_code=502,
                detail="The stream server returned a redirect without a Location header.",
            )
        if redirect_count >= max_redirects:
            raise HTTPException(
                status_code=502,
                detail="The stream server redirected too many times.",
            )
        try:
            current_url = urljoin(str(response.url), location)
        except ValueError as exc:
            raise HTTPException(
                status_code=502,
                detail="The stream server returned an invalid redirect URL.",
            ) from exc

    raise HTTPException(
        status_code=502,
        detail="The stream server redirected too many times.",
    )


async def _proxy_stream(
    request: Request,
    *,
    target: str,
    host: str,
    src: str,
    token: str,
    rewrite_playlist: Callable[..., str],
    error_message: str,
    reject_private_redirect: bool = False,
) -> Any:
    """Fetch a stream target for the browser. Proxy authorization stays in each backend."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    headers.update(_upstream_referer(host, src))
    byte_range = request.headers.get("range")
    if byte_range:
        headers["Range"] = byte_range

    if src in ("skonflix", "sto", "koddo", "watchluna", "streamxtv", "torrent"):
        client = httpx.AsyncClient(follow_redirects=True, timeout=30)
    else:
        client = _lm_client(30)
    try:
        upstream = await _send_stream_request(
            client,
            target,
            headers,
            reject_private_redirect=reject_private_redirect,
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail="The stream server did not answer: %s" % exc) from exc
    except Exception:
        await client.aclose()
        raise

    final_url = str(upstream.url)
    final_host = (urlparse(final_url).hostname or "").lower()
    if upstream.status_code >= 400 or (reject_private_redirect and not _public_host(final_host)):
        code = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        if code >= 400:
            raise HTTPException(status_code=502, detail=error_message % code)
        raise HTTPException(status_code=502, detail="The stream server redirected to a local host.")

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
        try:
            text = rewrite_playlist(body.decode("utf-8", "replace"), final_url, token, src=src)
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail="The stream playlist could not be rewritten."
            ) from exc
        return Response(
            content=text,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    if src == "streamxtv" and (
        "subrip" in content_type
        or "srt" in content_type
        or urlparse(final_url).path.lower().endswith(".srt")
    ):
        try:
            body = await upstream.aread()
        finally:
            await upstream.aclose()
            await client.aclose()
        if len(body) > PLAYLIST_LIMIT:
            raise HTTPException(status_code=502, detail="The subtitle file is too large.")
        return Response(
            content=_srt_to_vtt(body.decode("utf-8-sig", "replace")),
            media_type="text/vtt",
            headers={"Cache-Control": "no-store"},
        )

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


def _shape_success(
    result: Dict[str, Any],
    *,
    source: str,
    tmdb_id: str,
    started: float,
    ttl_seconds: int,
    build_proxy_url: Callable[[str, str], str],
) -> Dict[str, Any]:
    """Add proxy links and common success fields to a resolver answer."""
    src = "" if source == "lookmovie" else source
    _attach_proxy_urls(result, lambda url: build_proxy_url(url, src))
    result.update(
        {
            "status": "success",
            "tmdb_id": result.get("tmdb_id") or tmdb_id or None,
            "cached_at": int(time.time()),
            "ttl_seconds": ttl_seconds,
            "took_ms": int((time.time() - started) * 1000),
        }
    )
    return result


def _health_payload(*, version: str, cache: str) -> Dict[str, Any]:
    """Common health answer for both backends."""
    return {
        "status": "ok",
        "service": "syco23-lookmovie-resolver",
        "cache": cache,
        "version": version,
        "tmdb": bool(TMDB_API_KEY),
        "proxy": bool(LOOKMOVIE_PROXY),
        "auth": bool(ACCESS_TOKEN),
        "sources": list(SOURCE_DEFAULTS),
        "torrent_debrid": bool(os.getenv("TORRENTIO_DEBRID", "").strip()),
    }


def _prepare_tmdb_params(query: Any) -> Dict[str, str]:
    """Copy TMDB proxy query values, map lang, drop api_key and add the server key."""
    params = {str(key): str(value) for key, value in dict(query).items()}
    params.pop("api_key", None)
    lang = params.pop("lang", "").strip()
    if lang:
        params["language"] = _tmdb_language(lang)
    params["api_key"] = TMDB_API_KEY
    return params
