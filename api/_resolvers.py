"""
CINEWIRE — shared stream resolver logic.

Both backends import this module:
- api/index.py (Vercel function)
- syco23-resolver/app.py (local FastAPI app, Docker)

The module talks to the upstream sites and TMDB. It does not own FastAPI
routes, caches, request validation, token checks or proxy code; those shared
helpers live in api/_backend_shared.py. Resolver answers contain raw `url`
values; each backend adds its own `proxy_url` fields.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from cachetools import TTLCache

log = logging.getLogger("cinewire-resolver")

LOOKMOVIE_BASE = os.getenv("LOOKMOVIE_BASE", "https://www.lookmovie2.to").rstrip("/")
LOOKMOVIE_API = os.getenv("LOOKMOVIE_API", "https://lmscript.xyz").rstrip("/")
# Skonflix streams through its watch player (watch.skonflix.com), which uses
# the Cinezo embed player. Cinezo asks third-party sources by TMDB ID.
SKONFLIX_BASE = os.getenv("SKONFLIX_BASE", "https://watch.skonflix.com").rstrip("/")
PUNKFLIX_BASE = os.getenv("PUNKFLIX_BASE", "https://punkflix.net").rstrip("/")
FLIKHUB_BASE = os.getenv("FLIKHUB_BASE", "https://proxy1.flikhub.net").rstrip("/")
VIDGOLD_BASE = os.getenv("VIDGOLD_BASE", "https://q.vidgold.vip").rstrip("/")
# s.to is served at serienstream.to (the old s.to domain no longer resolves).
STO_BASE = os.getenv("STO_BASE", "https://serienstream.to").rstrip("/")
# WatchLuna and Koddo share one Cine catalog and Glendale player API. Cloudflare
# challenges server requests to watchluna.com, so both sites use the shared API
# at koddo.to for search, title data, the player gate and the stream warm-up.
KODDO_BASE = os.getenv("KODDO_BASE", "https://koddo.to").rstrip("/")
WATCHLUNA_BASE = os.getenv("WATCHLUNA_BASE", "https://watchluna.com").rstrip("/")
# StreamXTV is an English catalog at streamxtv.cloud. Its ad-free default
# players (FrameX TV) return HLS playlists through api.framextv.pro.
STREAMXTV_BASE = os.getenv("STREAMXTV_BASE", "https://streamxtv.cloud").rstrip("/")
STREAMXTV_API = os.getenv("STREAMXTV_API", "https://api.streamxtv.pro/api").rstrip("/")
FRAMEXTV_API = os.getenv("FRAMEXTV_API", "https://api.framextv.pro").rstrip("/")
FRAMEXTV_ORIGIN = os.getenv("FRAMEXTV_ORIGIN", "https://framextv.pro").rstrip("/")
STREAMXTV_BUDGET_SECONDS = float(os.getenv("STREAMXTV_BUDGET_SECONDS", "24"))
# Torrentio is the public Stremio addon at torrentio.strem.fun. It maps IMDb
# IDs to torrents from public trackers with quality, language flags, seeders,
# size and (with a debrid key) direct HTTP links. Without a debrid path the
# browser plays the chosen magnet with WebTorrent over WebRTC.
TORRENTIO_BASE = os.getenv("TORRENTIO_BASE", "https://torrentio.strem.fun").rstrip("/")
TORRENTIO_DEBRID = os.getenv("TORRENTIO_DEBRID", "").strip().strip("/")
TORRENT_BUDGET_SECONDS = float(os.getenv("TORRENT_BUDGET_SECONDS", "12"))
TORRENT_MAX_RESULTS = max(1, int(os.getenv("TORRENT_MAX_RESULTS", "8")))
TMDB_BASE = "https://api.themoviedb.org/3"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()


def _parse_proxy_list(*sources: str) -> List[str]:
    """Read proxy URLs from JSON, comma-separated, or newline-separated env values."""
    proxies: List[str] = []
    seen = set()
    for source in sources:
        text = (source or "").strip()
        if not text:
            continue
        values: List[str] = []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
            except ValueError:
                loaded = None
            if isinstance(loaded, list):
                values = [str(item) for item in loaded]
        if not values:
            values = [part for line in text.splitlines() for part in line.split(",")]
        for value in values:
            proxy = value.strip().strip("'\"")
            if not proxy:
                continue
            if "://" not in proxy:
                proxy = "http://" + proxy
            if proxy not in seen:
                seen.add(proxy)
                proxies.append(proxy)
    return proxies


# Optional HTTP proxies for LookMovie and its CDN, in the form
# http://user:pass@host:port. LOOKMOVIE_PROXIES takes a JSON list or a
# comma/newline separated list; LOOKMOVIE_PROXY remains supported for a single
# proxy. Proxies are tried in order and the one that resolved a stream is kept
# for its playback so the CDN sees the same exit IP throughout.
LOOKMOVIE_PROXY = os.getenv("LOOKMOVIE_PROXY", "").strip()
LOOKMOVIE_PROXIES = _parse_proxy_list(
    os.getenv("LOOKMOVIE_PROXIES", ""),
    LOOKMOVIE_PROXY,
)
# LookMovie sometimes answers HTTP 500/502 for a short time under load. Retry
# those errors inside a total time budget that fits the function time limit.
LOOKMOVIE_RETRY_ATTEMPTS = max(1, int(os.getenv("LOOKMOVIE_RETRY_ATTEMPTS", "6")))
LOOKMOVIE_RETRY_TIMEOUT = float(os.getenv("LOOKMOVIE_RETRY_TIMEOUT", "6"))
LOOKMOVIE_RETRY_DELAY = float(os.getenv("LOOKMOVIE_RETRY_DELAY", "0.3"))
LOOKMOVIE_RETRY_MAX_DELAY = float(os.getenv("LOOKMOVIE_RETRY_MAX_DELAY", "1.5"))
LOOKMOVIE_BUDGET_SECONDS = float(os.getenv("LOOKMOVIE_BUDGET_SECONDS", "20"))
LOOKMOVIE_RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}

tmdb_cache: TTLCache = TTLCache(maxsize=200, ttl=3600)

class ResolverError(Exception):
    """LookMovie could not give us a stream. The message goes to the page."""


class ProxyAttemptError(ResolverError):
    """A proxy attempt failed; another proxy in the pool may still work."""


def _lm_blocked_message() -> str:
    """Explain an HTTP 403: a configured proxy has its own exit IP."""
    if LOOKMOVIE_PROXY or LOOKMOVIE_PROXIES:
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


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def _lm_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": LOOKMOVIE_BASE,
        "Referer": LOOKMOVIE_BASE + "/",
    }


def _proxy_for(proxy_index: Optional[int]) -> Optional[str]:
    """The proxy URL used for one resolve/playback, or None when none is set."""
    if not LOOKMOVIE_PROXIES:
        return None
    if proxy_index is None:
        return LOOKMOVIE_PROXIES[0]
    if 0 <= proxy_index < len(LOOKMOVIE_PROXIES):
        return LOOKMOVIE_PROXIES[proxy_index]
    return None


def _lm_client(
    timeout: float = 25, proxy: Optional[str] = None
) -> httpx.AsyncClient:
    """HTTP client for LookMovie and its CDN.

    LookMovie blocks most server networks (Vercel and other clouds get HTTP 403),
    and its CDN only accepts stream links from the IP that asked for them. The
    chosen proxy stays the same for the API call and the later stream calls.
    """
    kwargs: Dict[str, Any] = {"follow_redirects": True, "timeout": timeout}
    if proxy is None:
        proxy = _proxy_for(None)
    if proxy:
        kwargs["proxy"] = proxy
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


def _public_host(host: str) -> bool:
    """Reject IP literals and common local-only DNS suffixes.

    This is hostname policy, not DNS pinning: public-looking names are not
    resolved here, so deployments should treat DNS rebinding as a residual risk.
    """
    low = (host or "").strip().lower().rstrip(".")
    if not low or "." not in low:
        return False
    try:
        ipaddress.ip_address(low)
        return False
    except ValueError:
        blocked_suffixes = (
            ".local",
            ".localhost",
            ".internal",
            ".localdomain",
            ".home.arpa",
            ".lan",
            ".intranet",
        )
        return low != "localhost" and not low.endswith(blocked_suffixes)


def _attach_proxy_urls(
    result: Dict[str, Any], build_url: Callable[[str], str]
) -> Dict[str, Any]:
    """Set proxy_url on every stream and subtitle with the backend's link builder."""
    for item in result.get("playable_urls") or []:
        url = str(item.get("url") or "") if isinstance(item, dict) else ""
        # Torrent magnets play in the browser with WebTorrent; the HTTP proxy
        # only handles real HTTP(S) stream and debrid links.
        if url.startswith(("http://", "https://")):
            item["proxy_url"] = build_url(url)
    for sub in result.get("subtitles") or []:
        url = str(sub.get("url") or "") if isinstance(sub, dict) else ""
        if url.startswith(("http://", "https://")):
            sub["proxy_url"] = build_url(url)
    return result


CINEZO_CDN_HOSTS = ("punkflix.net", "flikhub.net", "vidgold.vip")


def _upstream_referer(host: str, src: str = "") -> Dict[str, str]:
    """CDN headers that match the host. Skonflix streams need the Cinezo player origin."""
    if src == "torrent":
        return {}
    if src in ("koddo", "watchluna"):
        return {"Origin": KODDO_BASE, "Referer": KODDO_BASE + "/"}
    if src == "streamxtv":
        return {"Origin": FRAMEXTV_ORIGIN, "Referer": FRAMEXTV_ORIGIN + "/"}
    for domain in CINEZO_CDN_HOSTS:
        if host == domain or host.endswith("." + domain):
            return {
                "Origin": "https://player.cinezo.live",
                "Referer": "https://player.cinezo.live/",
            }
    return {"Origin": LOOKMOVIE_BASE, "Referer": LOOKMOVIE_BASE + "/"}


def _quality_rank(quality: str) -> int:
    """Numeric height of a quality label: 4K, 1440p, 1080p, 720p, 480p, HD, Auto."""
    low = str(quality or "").lower()
    if "4k" in low or "2160" in low:
        return 2160
    if "1440" in low or "2k" in low:
        return 1440
    match = re.search(r"(\d{3,4})", low)
    if match:
        return int(match.group(1))
    if "hd" in low:
        return 720
    return 0


def _minutes_label(minutes: float) -> str:
    total = int(round(minutes))
    return "%d h %02d min" % (total // 60, total % 60)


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
            }
        )
    return ordered, subtitles


def _playable_urls(ordered: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    stream_headers = {"User-Agent": USER_AGENT, "Referer": LOOKMOVIE_BASE + "/"}
    return [
        {
            "url": url,
            "quality": quality or "HD",
            "type": "hls",
            "server": "LookMovie",
            "headers": stream_headers,
        }
        for quality, url in ordered
    ]


# ---------------------------------------------------------------------------
# Skonflix
# ---------------------------------------------------------------------------

_ISO2 = {
    "eng": "en", "ger": "de", "deu": "de", "fre": "fr", "fra": "fr",
    "spa": "es", "ita": "it", "por": "pt", "rus": "ru", "hin": "hi",
    "jpn": "ja", "kor": "ko", "chi": "zh", "zho": "zh", "ara": "ar",
    "tur": "tr", "pol": "pl", "dut": "nl", "nld": "nl", "swe": "sv",
    "nor": "no", "dan": "da", "fin": "fi", "cze": "cs", "ces": "cs",
    "gre": "el", "ell": "el", "heb": "he", "hun": "hu", "rum": "ro",
    "ron": "ro", "ukr": "uk", "vie": "vi", "tha": "th", "ind": "id",
    "may": "ms", "msa": "ms", "per": "fa", "fas": "fa", "bul": "bg",
    "hrv": "hr", "srp": "sr", "slo": "sk", "slk": "sk", "slv": "sl",
    "lit": "lt", "lav": "lv", "est": "et", "und": "",
}


def _iso2(code: Any) -> str:
    raw = str(code or "").strip().lower()
    if len(raw) == 3:
        return _ISO2.get(raw, raw[:2])
    return raw[:2] if len(raw) > 2 else raw


def _skonflix_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://player.cinezo.live/",
        "Origin": "https://player.cinezo.live",
    }


def _resolution_label(resolution: Any) -> str:
    nums = [int(n) for n in re.findall(r"\d+", str(resolution or ""))]
    width = nums[0] if nums else 0
    if width >= 3800:
        return "4K"
    if width >= 1800:
        return "1080p"
    if width >= 1200:
        return "720p"
    return "HD"


async def _json_retry(
    client: httpx.AsyncClient,
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]] = None,
    attempts: int = 3,
) -> Optional[Dict[str, Any]]:
    """GET JSON and retry short failures (Cloudflare sometimes answers 403)."""
    for attempt in range(1, attempts + 1):
        try:
            resp = await client.get(url, params=params, headers=headers, timeout=12)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            log.info("Source %s answered HTTP %d (attempt %d/%d)", url.split("?")[0], resp.status_code, attempt, attempts)
        except (httpx.HTTPError, ValueError) as exc:
            log.info("Source %s failed: %s (attempt %d/%d)", url.split("?")[0], exc, attempt, attempts)
        if attempt < attempts:
            await asyncio.sleep(0.6 * attempt)
    return None


async def _hls_available(
    client: httpx.AsyncClient, url: str, headers: Dict[str, str]
) -> bool:
    try:
        resp = await client.get(url, headers=headers, timeout=12)
    except httpx.HTTPError:
        return False
    return resp.status_code == 200 and resp.text.lstrip().startswith("#EXTM3U")


def _skonflix_path(media_type: str, tmdb_id: str, season: int, episode: int) -> str:
    if media_type == "tv":
        return "tv/%s/%d/%d" % (tmdb_id, season, episode)
    return "movie/%s" % tmdb_id


async def resolve_skonflix(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    season: int = 1,
    episode: int = 1,
    media_type: str = "movie",
    direct: Optional[httpx.AsyncClient] = None,
    language: str = "en-US",
) -> Dict[str, Any]:
    """Stream links through Skonflix: its watch player asks Cinezo (by TMDB ID)."""
    tmdb_id = (tmdb_id or "").strip()
    info: Dict[str, Any] = {}
    if not tmdb_id.isdigit():
        info = await (_tmdb_tv if media_type == "tv" else _tmdb_movie)(
            direct or client, "", title, year, language
        )
        tmdb_id = str(info.get("id") or "").strip()
    if not tmdb_id.isdigit():
        raise ResolverError("Skonflix needs a TMDB ID, or a title that TMDB knows.")
    if not title.strip():
        title = str(info.get("name" if media_type == "tv" else "title") or "")
    label = "%s%s" % (title or tmdb_id, " (%s)" % year if year else "")

    streams: List[Dict[str, Any]] = []
    subtitles: List[Dict[str, str]] = []
    page_title = title
    page_year = year
    episode_title = ""

    # Primary source: Punkflix, the "Jennifer 4K" source Cinezo asks first.
    suffix = ("/tv/%s/%d/%d.json" if media_type == "tv" else "/movie/%s.json")
    punk_url = PUNKFLIX_BASE + (suffix % ((tmdb_id, season, episode) if media_type == "tv" else (tmdb_id,)))
    data = await _json_retry(client, punk_url, _skonflix_headers())
    if data:
        stream_obj = data.get("stream") if isinstance(data.get("stream"), dict) else {}
        quality_obj = data.get("quality") if isinstance(data.get("quality"), dict) else {}
        quality = _resolution_label(quality_obj.get("resolution"))
        seen_urls = set()
        for key in ("hls", "original", "remux"):
            url = str(stream_obj.get(key) or "").strip()
            if not url.startswith(("http://", "https://")) or url in seen_urls:
                continue
            seen_urls.add(url)
            streams.append(
                {
                    "url": url,
                    "quality": quality,
                    "type": "hls" if ".m3u8" in url.lower() else "mp4",
                    "server": "Skonflix",
                    "headers": {"User-Agent": USER_AGENT, "Referer": "https://player.cinezo.live/"},
                }
            )
        if streams:
            if media_type == "tv":
                page_title = str(data.get("series") or title or data.get("title") or "")
                episode_title = str(data.get("title") or "")
            else:
                page_title = str(data.get("title") or title)
            if data.get("year"):
                page_year = str(data.get("year"))
            for sub in data.get("subtitles") or []:
                if not isinstance(sub, dict):
                    continue
                url = str(sub.get("url") or sub.get("file") or "").strip()
                if not url.startswith(("http://", "https://")):
                    continue
                code = _iso2(sub.get("language") or sub.get("label"))
                subtitles.append(
                    {
                        "language": code,
                        "iso_code": code,
                        "url": url,
                    }
                )

    # Fallback: Cinezo's other source (Flikhub "Berlin").
    if not streams:
        params: Dict[str, Any] = {"id": tmdb_id, "mode": "json", "sources": "berlin", "hevc": "1"}
        if media_type == "tv":
            params["season"] = str(season)
            params["episode"] = str(episode)
        data = await _json_retry(client, "%s/%s" % (FLIKHUB_BASE, media_type), _skonflix_headers(), params=params)
        source_obj = data.get("source") if data else None
        if isinstance(source_obj, dict):
            url = str(source_obj.get("url") or "").strip()
            if url.startswith(("http://", "https://")) and await _hls_available(client, url, _skonflix_headers()):
                streams.append(
                    {
                        "url": url,
                        "quality": "Auto",
                        "type": "hls" if ".m3u8" in url.lower() else "mp4",
                        "server": "Skonflix",
                        "headers": {"User-Agent": USER_AGENT, "Referer": "https://player.cinezo.live/"},
                    }
                )

    # Fallback: Cinezo's Anne source (direct HLS URL).
    if not streams:
        path = _skonflix_path(media_type, tmdb_id, season, episode)
        url = "%s/pk/%s/index.m3u8" % (VIDGOLD_BASE, path)
        if await _hls_available(client, url, _skonflix_headers()):
            streams.append(
                {
                    "url": url,
                    "quality": "HD",
                    "type": "hls",
                    "server": "Skonflix",
                    "headers": {"User-Agent": USER_AGENT, "Referer": "https://player.cinezo.live/"},
                }
            )

    if not streams:
        raise ResolverError(
            'Skonflix has no stream for "%s" right now.' % label
        )

    result: Dict[str, Any] = {
        "title": page_title or title,
        "year": page_year,
        "type": media_type,
        "source": "skonflix",
        "skonflix_tmdb_id": tmdb_id,
        "play_page": "%s/%s" % (SKONFLIX_BASE, _skonflix_path(media_type, tmdb_id, season, episode)),
        "playable_urls": streams,
        "subtitles": subtitles,
    }
    if media_type == "tv":
        result.update(
            {
                "season": season,
                "episode": episode,
                "episode_title": episode_title,
            }
        )
    return result


# ---------------------------------------------------------------------------
# WatchLuna / Koddo (shared Cine catalog and Glendale player)
# ---------------------------------------------------------------------------

_CINE_REF_KEY = (17, 43, 91, 7)
_CINE_COOKIES: Dict[str, str] = {}


def _cine_store_cookies(resp: httpx.Response) -> None:
    for name, value in resp.cookies.items():
        if value:
            _CINE_COOKIES[name] = value


def _cine_headers(lang: str = "en") -> Dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8" if lang == "de" else "en-US,en;q=0.9,de;q=0.8",
        "Origin": KODDO_BASE,
        "Referer": "%s/%s" % (KODDO_BASE, lang or "en"),
    }
    if _CINE_COOKIES:
        headers["Cookie"] = "; ".join("%s=%s" % item for item in _CINE_COOKIES.items())
    return headers


def _cine_embed_tmdb(embed_ref: Any, title_id: str) -> Optional[int]:
    """Decode the site's embed_ref into the TMDB ID it carries."""
    if not isinstance(embed_ref, list) or not embed_ref:
        return None
    if not re.fullmatch(r"[a-z0-9]{8}", title_id or "") or not re.search(r"[a-z]", title_id):
        return None
    try:
        raw = "".join(
            chr(int(value) ^ _CINE_REF_KEY[index % 4] ^ ord(title_id[index % 8]))
            for index, value in enumerate(embed_ref)
        )
    except (TypeError, ValueError):
        return None
    match = re.fullmatch(r"([1-9]\d*):([a-z0-9]{8})", raw)
    if not match or match.group(2) != title_id:
        return None
    return int(match.group(1))


def _cine_solve_pow(challenge: str, bits: int, count: int) -> List[int]:
    """Solve the player-gate proof of work: nonces with `bits` leading zero bits."""
    if not 1 <= bits <= 32 or not 1 <= count <= 64:
        raise ResolverError("The Cine player gate sent an invalid challenge.")
    key = challenge[-32:]
    nonces: List[int] = []
    nonce = 0
    attempts = 0
    max_attempts = 2_000_000
    while len(nonces) < count:
        if attempts >= max_attempts:
            raise ResolverError("The Cine player gate proof of work took too long.")
        text = "%s.%d.%d" % (key, len(nonces), nonce)
        word = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)
        attempts += 1
        if (word >> (32 - bits)) == 0:
            nonces.append(nonce)
            nonce = 0
        else:
            nonce += 1
    return nonces


async def _cine_post_json(
    client: httpx.AsyncClient, url: str, payload: Dict[str, Any], headers: Dict[str, str]
) -> Dict[str, Any]:
    try:
        resp = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise ResolverError("The Cine player gate did not answer: %s" % exc) from exc
    if resp.status_code >= 400:
        raise ResolverError("The Cine player gate returned HTTP %d." % resp.status_code)
    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError("The Cine player gate returned an unexpected answer.") from exc
    if not isinstance(data, dict):
        raise ResolverError("The Cine player gate returned an unexpected answer.")
    _cine_store_cookies(resp)
    return data


async def _cine_status_grant(
    client: httpx.AsyncClient, title_key: str, lang: str
) -> Optional[Dict[str, Any]]:
    """Ask the gate status endpoint first; a saved clearance cookie yields a grant."""
    headers = _cine_headers(lang)
    headers["Accept"] = "*/*"
    try:
        resp = await client.get(
            KODDO_BASE + "/api/player-gate/status",
            params={"t": title_key, "e": "1"},
            headers=headers,
        )
    except httpx.HTTPError:
        return None
    _cine_store_cookies(resp)
    if resp.status_code >= 400:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if (
        isinstance(data, dict)
        and data.get("ok")
        and isinstance(data.get("grant"), str)
        and isinstance(data.get("pre"), str)
    ):
        return data
    return None


async def _cine_gate(client: httpx.AsyncClient, title_key: str, lang: str) -> Dict[str, Any]:
    """Get a Glendale grant for a title (or series episode) without a browser."""
    headers = _cine_headers(lang)
    headers["Accept"] = "*/*"
    last_error = "The Cine player gate refused the request."
    for attempt in range(2):
        try:
            challenge = await _cine_post_json(
                client, KODDO_BASE + "/api/player-gate/wait", {"c": 1}, headers
            )
        except ResolverError as exc:
            last_error = str(exc)
            if attempt == 0:
                await asyncio.sleep(1.5)
                continue
            raise
        if not challenge.get("ok") or not isinstance(challenge.get("q"), str):
            last_error = "The Cine player gate did not send a challenge."
            if attempt == 0:
                await asyncio.sleep(1.5)
                continue
            raise ResolverError(last_error)
        bits = _positive_int(challenge.get("b"), 0)
        count = _positive_int(challenge.get("n"), 0)
        started = time.monotonic()
        nonces = _cine_solve_pow(challenge["q"], bits, count)
        elapsed = int((time.monotonic() - started) * 1000)
        payload = {
            "r": "hang",
            "t": title_key,
            "v": secrets.token_hex(16),
            "p": "p" + secrets.token_hex(8),
            "s": "ts_" + secrets.token_hex(8),
            "e": True,
            "o": {"q": challenge["q"], "a": nonces, "ms": elapsed},
        }
        answer = await _cine_post_json(
            client, KODDO_BASE + "/api/player-gate/wait", payload, headers
        )
        if answer.get("ok") and isinstance(answer.get("grant"), str):
            return answer
        last_error = "The Cine player gate refused the request."
        if attempt == 0:
            await asyncio.sleep(2)
    raise ResolverError(last_error)


def _cine_name_match(row: Dict[str, Any], want: str) -> bool:
    got = _norm(row.get("name") or row.get("title") or "")
    target = _norm(want)
    if not got or not target:
        return False
    return got == target or got.startswith(target) or target in got or got in target


def _cine_candidate_score(
    row: Dict[str, Any], want: str, year: Optional[str], kind: str
) -> int:
    """Rank search rows. A name mismatch stays a candidate: embed_ref checks the TMDB ID."""
    row_kind = str(row.get("kind") or "").strip().lower()
    if row_kind and row_kind != kind:
        return -999
    got = _norm(row.get("name") or row.get("title") or "")
    target = _norm(want)
    if not got or not target:
        name_score = 0
    elif got == target:
        name_score = 8
    elif got.startswith(target) or target in got:
        name_score = 6
    elif got in target:
        name_score = 4
    else:
        name_score = 0
    year_score = 0
    row_year = _positive_int(row.get("year"), 0)
    if year and row_year:
        diff = abs(row_year - int(year))
        year_score = 3 if diff == 0 else (1 if diff == 1 else -4)
    return name_score + year_score


async def _cine_search_detail(
    client: httpx.AsyncClient,
    queries: List[str],
    tmdb_no: str,
    year: Optional[str],
    kind: str,
    lang: str,
) -> Tuple[str, Dict[str, Any]]:
    """Search the catalog and verify each candidate by its decoded embed_ref TMDB ID."""
    headers = _cine_headers(lang)
    path = "series" if kind == "series" else "movies"
    responded = False
    for query in queries:
        try:
            resp = await client.get(
                "%s/v1/search/%s" % (KODDO_BASE, quote(query, safe="")),
                params={"lang": lang},
                headers=headers,
            )
        except httpx.HTTPError:
            continue
        if resp.status_code >= 400:
            continue
        responded = True
        try:
            results = resp.json().get("results") or []
        except ValueError:
            results = []
        ranked: List[Tuple[int, Dict[str, Any]]] = []
        for row in results:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            score = _cine_candidate_score(row, query, year, kind)
            if score > -999:
                ranked.append((score, row))
        ranked.sort(key=lambda item: item[0], reverse=True)
        for score, row in ranked[:10]:
            title_id = str(row.get("id") or "").strip()
            if not re.fullmatch(r"[a-z0-9]{8}", title_id):
                continue
            try:
                info_resp = await client.get(
                    "%s/v1/%s/%s" % (KODDO_BASE, path, quote(title_id, safe="")),
                    params={"lang": lang},
                    headers=headers,
                )
            except httpx.HTTPError:
                continue
            if info_resp.status_code >= 400:
                continue
            try:
                candidate = info_resp.json()
            except ValueError:
                continue
            if not isinstance(candidate, dict):
                continue
            embed_tmdb = _cine_embed_tmdb(candidate.get("embed_ref"), title_id)
            if embed_tmdb is not None:
                if embed_tmdb != int(tmdb_no):
                    continue
            elif score <= 0 or not _cine_name_match(row, query):
                # No TMDB tag to check, so only accept a clear name match.
                continue
            return title_id, candidate
    if not responded:
        raise ResolverError("The Cine catalog did not answer.")
    return "", {}


def _cine_quality(src: Dict[str, Any]) -> Tuple[str, int]:
    quality = src.get("quality") if isinstance(src.get("quality"), dict) else {}
    height = _positive_int(quality.get("vertical_equivalent"), 0)
    if not height:
        height = _positive_int(quality.get("height"), 0)
    if not height:
        height = _positive_int(src.get("maxQuality"), 0)
    if not height and isinstance(src.get("qualities"), list):
        for value in src["qualities"]:
            height = max(height, _positive_int(value, 0))
    if height >= 2000:
        label = "4K"
    elif height >= 1000:
        label = "1080p"
    elif height >= 700:
        label = "720p"
    elif height >= 400:
        label = "480p"
    else:
        label = "%dp" % height if height else "Auto"
    return label, height


def _cine_streams(sources: Any, site: str) -> List[Dict[str, Any]]:
    rows: List[Tuple[int, int, int, Dict[str, Any]]] = []
    if not isinstance(sources, list):
        return []
    brand = "WatchLuna" if site == "watchluna" else "Koddo"
    for index, src in enumerate(sources):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        host = (urlparse(url).hostname or "").lower()
        if not _public_host(host):
            continue
        kind = str(src.get("type") or "").strip().lower()
        container = str(src.get("container") or "").strip().lower()
        is_hls = kind == "hls" or urlparse(url).path.lower().endswith(".m3u8")
        if not is_hls and container and container != "mp4":
            continue
        label, height = _cine_quality(src)
        direct = src.get("direct") is True
        source_id = str(src.get("id") or "")
        if direct and is_hls and source_id == "magnum":
            priority = 0
        elif direct and is_hls:
            priority = 1
        elif direct:
            priority = 2
        else:
            priority = 3
        rows.append(
            (
                priority,
                -height,
                index,
                {
                    "url": url,
                    "quality": label,
                    "type": "hls" if is_hls else "mp4",
                    "server": brand,
                    "headers": {"User-Agent": USER_AGENT, "Referer": KODDO_BASE + "/"},
                },
            )
        )
    if not rows:
        return []
    direct_rows = [row for row in rows if row[0] < 3]
    chosen = direct_rows or rows
    chosen.sort(key=lambda row: (row[0], row[1], row[2]))
    out: List[Dict[str, Any]] = []
    seen = set()
    for _, _, _, item in chosen:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        out.append(item)
    return out


async def resolve_cine(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    season: int = 1,
    episode: int = 1,
    media_type: str = "movie",
    site: str = "koddo",
    lang: str = "de",
    direct: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Stream links from WatchLuna / Koddo (shared Cine catalog, Glendale player)."""
    site = "watchluna" if site == "watchluna" else "koddo"
    brand = "WatchLuna" if site == "watchluna" else "Koddo"
    cine_lang = (lang or ("en" if site == "watchluna" else "de")).strip().lower()
    cine_lang = "de" if cine_lang.startswith("de") else "en"
    tmdb_lang = _tmdb_language(cine_lang)
    fetch = _tmdb_tv if media_type == "tv" else _tmdb_movie
    title_key = "name" if media_type == "tv" else "title"
    tmdb_no, title, year, info = await _tmdb_identify(
        client, direct, media_type, tmdb_id, title, year, tmdb_lang
    )
    if not tmdb_no.isdigit():
        raise ResolverError("%s needs a TMDB ID, or a title that TMDB knows." % brand)
    if not title.strip():
        raise ResolverError("The title is missing.")
    label = "%s%s" % (title, " (%s)" % year if year else "")

    kind = "series" if media_type == "tv" else "movie"
    original_key = "original_name" if media_type == "tv" else "original_title"
    queries: List[str] = []
    for name in (
        title,
        str(info.get(title_key) or ""),
        str(info.get(original_key) or ""),
    ):
        value = name.strip()
        if value and value not in queries:
            queries.append(value)
    chosen_id, detail = await _cine_search_detail(
        client, queries, tmdb_no, year, kind, cine_lang
    )
    if not chosen_id:
        alias_langs: List[str] = []
        if not info:
            alias_langs.append(tmdb_lang)
        if tmdb_lang != "en-US" and "en-US" not in alias_langs:
            alias_langs.append("en-US")
        for alias_lang in alias_langs:
            alias_info = info
            if not alias_info or tmdb_lang != alias_lang:
                try:
                    alias_info = await fetch(
                        direct or client, tmdb_no, title, year, alias_lang
                    )
                except ResolverError:
                    continue
            extra: List[str] = []
            for key in (title_key, original_key):
                value = str(alias_info.get(key) or "").strip()
                if value and value not in queries and value not in extra:
                    extra.append(value)
            if not extra:
                continue
            queries.extend(extra)
            chosen_id, detail = await _cine_search_detail(
                client, extra, tmdb_no, year, kind, cine_lang
            )
            if chosen_id:
                break
    if not chosen_id:
        raise ResolverError('%s has no match for "%s".' % (brand, label))

    if media_type == "tv":
        seasons = detail.get("seasons") if isinstance(detail.get("seasons"), list) else []
        season_row = next(
            (
                row
                for row in seasons
                if isinstance(row, dict) and _positive_int(row.get("season"), 0) == season
            ),
            None,
        )
        if seasons and season_row is None:
            raise ResolverError(
                '%s has no season %d for "%s".' % (brand, season, label)
            )
        if season_row:
            count = _positive_int(season_row.get("episode_count"), 0)
            if count and episode > count:
                raise ResolverError(
                    '%s has no episode %d in season %d for "%s".'
                    % (brand, episode, season, label)
                )
        title_key = "%s.%d.%d" % (chosen_id, season, episode)
    else:
        title_key = chosen_id

    gate = await _cine_status_grant(client, title_key, cine_lang)
    if not gate:
        gate = await _cine_gate(client, title_key, cine_lang)
    host = str(gate.get("pre") or "").strip().lower()
    grant = str(gate.get("grant") or "").strip()
    if (
        not host
        or not re.fullmatch(r"[a-z0-9.-]+", host)
        or not _public_host(host)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", grant)
    ):
        raise ResolverError("The Cine player gate returned an invalid grant.")
    stream_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Origin": KODDO_BASE,
        "Referer": KODDO_BASE + "/",
    }
    warm_url = "https://%s/c/v2/%s/warm" % (host, grant)
    try:
        warm_resp = await client.get(
            warm_url, params={"cv": "14", "pl": "1"}, headers=stream_headers
        )
    except httpx.HTTPError as exc:
        raise ResolverError("The Cine stream server did not answer: %s" % exc) from exc
    if warm_resp.status_code >= 400:
        raise ResolverError(
            "The Cine stream server returned HTTP %d." % warm_resp.status_code
        )
    try:
        warm = warm_resp.json()
    except ValueError as exc:
        raise ResolverError("The Cine stream server returned an unexpected answer.") from exc
    raw_sources = warm.get("sources") if isinstance(warm, dict) else []
    if not raw_sources:
        lists = warm.get("lists") if isinstance(warm, dict) else None
        at = lists.get("at") if isinstance(lists, dict) else ""
        if isinstance(at, str) and at.startswith(("http://", "https://")):
            raw_sources = [{"id": "magnum", "type": "hls", "direct": True, "url": at}]
    streams = _cine_streams(raw_sources, site)
    if not streams:
        raise ResolverError('%s has no stream for "%s" right now.' % (brand, label))

    page_title = str(detail.get("name") or title)
    page_year = str(detail.get("year") or year or "")
    site_base = WATCHLUNA_BASE if site == "watchluna" else KODDO_BASE
    watch_kind = "watch-tv" if media_type == "tv" else "watch-movie"
    result: Dict[str, Any] = {
        "title": page_title,
        "year": page_year,
        "type": media_type,
        "source": site,
        "tmdb_id": tmdb_no,
        "%s_id" % site: chosen_id,
        "play_page": "%s/%s/%s/%s" % (site_base, cine_lang, watch_kind, chosen_id),
        "playable_urls": streams,
        "subtitles": [],
    }
    if media_type == "tv":
        episode_title = ""
        prefetch_season = _positive_int(detail.get("prefetch_season"), 0)
        prefetch = detail.get("prefetch_episodes") if isinstance(detail.get("prefetch_episodes"), list) else []
        if not prefetch_season or prefetch_season == season:
            for item in prefetch:
                if isinstance(item, dict) and _positive_int(item.get("episode"), 0) == episode:
                    episode_title = str(item.get("name") or "")
                    break
        result.update(
            {
                "season": season,
                "episode": episode,
                "episode_title": episode_title,
            }
        )
    return result


# ---------------------------------------------------------------------------
# StreamXTV (streamxtv.cloud -> FrameX TV stream service)
# ---------------------------------------------------------------------------


def _streamxtv_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": STREAMXTV_BASE,
        "Referer": STREAMXTV_BASE + "/",
    }


def _framextv_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": FRAMEXTV_ORIGIN,
        "Referer": FRAMEXTV_ORIGIN + "/",
    }


def _srt_to_vtt(text: str) -> str:
    """Convert SubRip subtitles to WebVTT, so the browser track can show them."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if text.lstrip().startswith("WEBVTT"):
        return text
    lines = text.splitlines()
    out = ["WEBVTT", ""]
    for index, line in enumerate(lines):
        if re.fullmatch(r"\d+", line.strip()):
            nxt = index + 1
            while nxt < len(lines) and not lines[nxt].strip():
                nxt += 1
            if nxt < len(lines) and "-->" in lines[nxt]:
                continue
        out.append(re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", line))
    return "\n".join(out).strip() + "\n"


def _streamxtv_lang_code(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("_", "-")
    if not raw:
        return ""
    if re.fullmatch(r"[a-z]{3}", raw):
        return _iso2(raw)
    if re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]{2,4})?", raw):
        return raw
    return ""


def _streamxtv_subtitles(rows: Any) -> List[Dict[str, str]]:
    candidates: List[Tuple[int, int, str, Dict[str, str]]] = []
    if not isinstance(rows, list):
        return []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        host = (urlparse(url).hostname or "").lower()
        if not _public_host(host):
            continue
        code = _streamxtv_lang_code(row.get("lang") or row.get("language"))
        label = str(row.get("label") or row.get("language") or "").strip()
        label = re.sub(r"(?i)^subtitles\s*[•·:\-]\s*", "", label).strip()
        label = re.sub(r"\s*\(\d+\)$", "", label).strip()
        if not label:
            label = code or "Unknown"
        candidates.append(
            (
                0 if code else 1,
                index,
                label.lower(),
                {
                    "language": label,
                    "iso_code": code,
                    "url": url,
                },
            )
        )
    candidates.sort(key=lambda item: (item[0], item[1]))
    out: List[Dict[str, str]] = []
    seen = set()
    for _, _, key, item in candidates:
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def _streamxtv_working_subtitles(
    client: httpx.AsyncClient, subtitles: List[Dict[str, str]], deadline: float
) -> List[Dict[str, str]]:
    """Keep only subtitle hosts that answer, so the page offers no dead tracks."""
    if not subtitles:
        return []
    status: Dict[str, bool] = {}
    for sub in subtitles:
        host = (urlparse(sub.get("url") or "").hostname or "").lower()
        if host in status:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            status[host] = False
            continue
        try:
            async with client.stream(
                "GET",
                sub["url"],
                headers=_framextv_headers(),
                timeout=min(10.0, remaining),
            ) as resp:
                status[host] = resp.status_code < 400
        except httpx.HTTPError:
            status[host] = False
    return [
        sub
        for sub in subtitles
        if status.get((urlparse(sub.get("url") or "").hostname or "").lower())
    ]


def _streamxtv_streams(payload: Any) -> List[Dict[str, Any]]:
    """Playable links from one FrameX TV stream answer."""
    if not isinstance(payload, dict) or not isinstance(payload.get("sources"), list):
        return []
    framex_host = (urlparse(FRAMEXTV_API).hostname or "").lower()
    rows: List[Tuple[int, int, int, Dict[str, Any]]] = []
    for index, src in enumerate(payload["sources"]):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        host = (urlparse(url).hostname or "").lower()
        if not _public_host(host):
            continue
        kind = str(src.get("type") or "").strip().lower()
        path = urlparse(url).path.lower()
        if kind not in ("hls", "mp4"):
            if path.endswith(".mp4"):
                kind = "mp4"
            elif host == framex_host or path.endswith(".m3u8") or path.endswith("/api/proxy"):
                kind = "hls"
            else:
                continue
        quality = str(src.get("quality") or "Auto").strip() or "Auto"
        via_proxy = host == framex_host
        rows.append(
            (
                0 if via_proxy else 1,
                -_quality_rank(quality),
                index,
                {
                    "url": url,
                    "quality": quality,
                    "type": kind,
                    "server": "StreamXTV",
                    "headers": {
                        "User-Agent": USER_AGENT,
                        "Referer": FRAMEXTV_ORIGIN + "/",
                    },
                },
            )
        )
    rows.sort(key=lambda row: (row[0], row[1], row[2]))
    out: List[Dict[str, Any]] = []
    seen = set()
    for _, _, _, item in rows:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        out.append(item)
    return out


def _streamxtv_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        raise ResolverError("StreamXTV took too long to answer.")
    return remaining


async def _streamxtv_search_id(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str],
    media_type: str,
    deadline: float,
) -> str:
    """Find a StreamXTV TMDB ID with the site's own search, without TMDB."""
    headers = _streamxtv_headers()
    try:
        resp = await client.get(
            STREAMXTV_API + "/search",
            params={"q": title.strip()},
            headers=headers,
            timeout=min(15.0, _streamxtv_remaining(deadline)),
        )
    except httpx.HTTPError:
        return ""
    if resp.status_code >= 400:
        return ""
    try:
        data = resp.json()
    except ValueError:
        return ""
    rows = data.get("results") if isinstance(data, dict) else None
    want = _norm(title)
    kind = "tv" if media_type == "tv" else "movie"
    ranked: List[Tuple[int, int, str]] = []
    for index, row in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(row, dict):
            continue
        if str(row.get("type") or "").strip().lower() != kind:
            continue
        rid = str(row.get("id") or "").strip()
        got = _norm(row.get("title") or "")
        if not rid.isdigit() or not got or not want:
            continue
        if got == want:
            score = 0
        elif got.startswith(want) or want in got or got in want:
            score = 1
        else:
            continue
        ranked.append((score, index, rid))
    ranked.sort()
    kind_path = "tv" if kind == "tv" else "movies"
    for _, _, rid in ranked[:5]:
        if not (year or "").isdigit():
            return rid
        try:
            detail_resp = await client.get(
                "%s/%s/%s" % (STREAMXTV_API, kind_path, rid),
                headers=headers,
                timeout=min(15.0, _streamxtv_remaining(deadline)),
            )
        except httpx.HTTPError:
            return ""
        if detail_resp.status_code != 200:
            continue
        try:
            detail = detail_resp.json()
        except ValueError:
            continue
        got_year = str((detail or {}).get("year") or "").strip() if isinstance(detail, dict) else ""
        if got_year.isdigit() and abs(int(got_year) - int(year)) > 1:
            continue
        return rid
    return ""


async def _framextv_stream_request(
    client: httpx.AsyncClient, params: Dict[str, str], timeout: float = 20.0
) -> Dict[str, Any]:
    """Ask the FrameX TV stream service for one title or episode."""
    try:
        resp = await client.get(
            FRAMEXTV_API + "/api/stream",
            params=params,
            headers=_framextv_headers(),
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise ResolverError("The StreamXTV stream service did not answer: %s" % exc) from exc
    if resp.status_code >= 400:
        raise ResolverError(
            "The StreamXTV stream service returned HTTP %d." % resp.status_code
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise ResolverError(
            "The StreamXTV stream service returned an unexpected answer."
        ) from exc
    return data if isinstance(data, dict) else {}


async def resolve_streamxtv(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    season: int = 1,
    episode: int = 1,
    media_type: str = "movie",
    lang: str = "en",
    direct: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Stream links from StreamXTV (streamxtv.cloud, FrameX TV players)."""
    brand = "StreamXTV"
    deadline = time.monotonic() + STREAMXTV_BUDGET_SECONDS
    tmdb_lang = _tmdb_language(lang)
    tmdb_no, title, year, _ = await _tmdb_identify(
        client, direct, media_type, tmdb_id, title, year, tmdb_lang
    )
    if not tmdb_no.isdigit() and title.strip():
        tmdb_no = await _streamxtv_search_id(client, title, year, media_type, deadline)
    label = "%s%s" % (title.strip() or "TMDB %s" % tmdb_no, " (%s)" % year if year else "")
    if not tmdb_no.isdigit():
        raise ResolverError('%s has no match for "%s".' % (brand, label))

    headers = _streamxtv_headers()
    kind_path = "tv" if media_type == "tv" else "movies"
    try:
        detail_resp = await client.get(
            "%s/%s/%s" % (STREAMXTV_API, kind_path, quote(tmdb_no, safe="")),
            headers=headers,
            timeout=min(20.0, _streamxtv_remaining(deadline)),
        )
    except httpx.HTTPError as exc:
        raise ResolverError("StreamXTV did not answer: %s" % exc) from exc
    if detail_resp.status_code == 404:
        raise ResolverError('StreamXTV has no match for "%s".' % label)
    if detail_resp.status_code >= 400:
        raise ResolverError("StreamXTV returned HTTP %d." % detail_resp.status_code)
    try:
        detail = detail_resp.json()
    except ValueError as exc:
        raise ResolverError("StreamXTV returned an unexpected answer.") from exc
    if not isinstance(detail, dict):
        raise ResolverError("StreamXTV returned an unexpected answer.")

    page_title = str(detail.get("title") or title or "").strip()
    page_year = str(detail.get("year") or year or "").strip()
    if not page_title:
        page_title = "TMDB %s" % tmdb_no
    label = "%s%s" % (page_title, " (%s)" % page_year if page_year else "")

    episode_title = ""
    if media_type == "tv":
        total_seasons = _positive_int(detail.get("totalSeasons"), 0)
        if total_seasons and season > total_seasons:
            raise ResolverError('StreamXTV has no season %d for "%s".' % (season, label))
        season_resp = None
        try:
            season_resp = await client.get(
                "%s/tv/%s/season/%d" % (STREAMXTV_API, quote(tmdb_no, safe=""), season),
                headers=headers,
                timeout=min(20.0, _streamxtv_remaining(deadline)),
            )
        except httpx.HTTPError:
            season_resp = None
        episodes: List[Any] = []
        if season_resp is not None and season_resp.status_code == 200:
            try:
                season_data = season_resp.json()
            except ValueError:
                season_data = {}
            if isinstance(season_data, dict) and isinstance(season_data.get("episodes"), list):
                episodes = season_data["episodes"]
        if episodes:
            ep_row = next(
                (
                    row
                    for row in episodes
                    if isinstance(row, dict)
                    and _positive_int(row.get("num"), 0) == episode
                ),
                None,
            )
            if ep_row is None:
                raise ResolverError(
                    'StreamXTV has no episode %d in season %d for "%s".'
                    % (episode, season, label)
                )
            episode_title = str(ep_row.get("title") or "").strip()

    base_params: Dict[str, str] = {
        "type": "tv" if media_type == "tv" else "movie",
        "id": tmdb_no,
    }
    if media_type == "tv":
        base_params.update({"season": str(season), "episode": str(episode)})

    candidates: List[str] = [""]
    tried: List[str] = []
    fallbacks = ("zephyr", "cobalt", "drift", "light", "aether")
    streams: List[Dict[str, Any]] = []
    subtitles: List[Dict[str, str]] = []
    last_error = ""
    for _ in range(10):
        if not candidates:
            break
        if time.monotonic() >= deadline - 0.5:
            last_error = last_error or "StreamXTV took too long to answer."
            break
        provider = candidates.pop(0)
        if provider in tried:
            continue
        tried.append(provider)
        params = dict(base_params)
        if provider:
            params["provider"] = provider
        payload: Dict[str, Any] = {}
        try:
            payload = await _framextv_stream_request(
                client, params, timeout=min(20.0, _streamxtv_remaining(deadline))
            )
        except ResolverError as exc:
            last_error = str(exc)
        else:
            streams = _streamxtv_streams(payload)
            if streams:
                subtitles = await _streamxtv_working_subtitles(
                    client,
                    _streamxtv_subtitles(payload.get("subtitles")),
                    deadline,
                )
                break
            last_error = str(payload.get("error") or "No playable source was returned.")
        for alt in payload.get("alternates") or []:
            if not isinstance(alt, str):
                continue
            alt = alt.strip()
            if alt and alt not in tried and alt not in candidates:
                candidates.append(alt)
        if not candidates:
            for alt in fallbacks:
                if alt not in tried and alt not in candidates:
                    candidates.append(alt)

    if not streams:
        detail_text = " (%s)" % last_error[:200] if last_error else ""
        raise ResolverError(
            '%s has no stream for "%s" right now.%s' % (brand, label, detail_text)
        )

    result: Dict[str, Any] = {
        "title": page_title,
        "year": page_year,
        "type": media_type,
        "source": "streamxtv",
        "tmdb_id": tmdb_no,
        "play_page": "%s/watch/%s/%s"
        % (STREAMXTV_BASE, "tv" if media_type == "tv" else "movie", tmdb_no),
        "playable_urls": streams,
        "subtitles": subtitles,
    }
    if media_type == "tv":
        result["play_page"] = "%s/%d/%d" % (result["play_page"], season, episode)
        result.update(
            {
                "season": season,
                "episode": episode,
                "episode_title": episode_title,
            }
        )
    return result


# ---------------------------------------------------------------------------
# s.to (serienstream.to)
# ---------------------------------------------------------------------------

_VOE_MARKERS = ("@$", "^^", "~@", "%?", "*~", "!!", "#&")
_ROT13 = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm",
)


def _sto_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        "Referer": STO_BASE + "/",
    }


def _voe_decode(raw: str) -> Dict[str, Any]:
    """Decode the JSON payload a VOE embed page carries in application/json."""
    text = (raw or "").translate(_ROT13)
    for marker in _VOE_MARKERS:
        text = text.replace(marker, "_")
    text = text.replace("_", "")
    text += "=" * (-len(text) % 4)
    try:
        first = base64.b64decode(text)
        shifted = "".join(chr((byte - 3) & 0xFF) for byte in first)[::-1]
        shifted += "=" * (-len(shifted) % 4)
        decoded = base64.b64decode(shifted)
        data = json.loads(decoded.decode("utf-8", "replace"))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


async def _voe_stream(client: httpx.AsyncClient, embed_url: str) -> Dict[str, Any]:
    """HLS list and subtitles from one VOE embed page."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        "Referer": STO_BASE + "/",
    }
    try:
        resp = await client.get(embed_url, headers=headers, timeout=20)
    except httpx.HTTPError as exc:
        raise ResolverError("VOE did not answer: %s" % exc) from exc
    if resp.status_code >= 400:
        raise ResolverError("VOE returned HTTP %d." % resp.status_code)
    html = resp.text
    page_url = str(resp.url)
    # voe.sx rotates its embed domain with a script redirect.
    if 'type="application/json"' not in html and "type='application/json'" not in html:
        match = re.search(r"window\.location\.href\s*=\s*['\"]([^'\"]+)['\"]", html) or re.search(
            r"https?://[^'\"<>\s]+/e/[A-Za-z0-9]+", html
        )
        if match:
            target = match.group(1) if match.lastindex else match.group(0)
            target = urljoin(page_url, target)
            try:
                resp = await client.get(target, headers=headers, timeout=20)
            except httpx.HTTPError as exc:
                raise ResolverError("VOE did not answer: %s" % exc) from exc
            if resp.status_code >= 400:
                raise ResolverError("VOE returned HTTP %d." % resp.status_code)
            html = resp.text
            page_url = str(resp.url)

    payload: Dict[str, Any] = {}
    for raw in re.findall(
        r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if isinstance(value, list) and value and isinstance(value[0], str):
            payload = _voe_decode(value[0])
        elif isinstance(value, dict):
            payload = value
        if payload.get("source"):
            break

    source = str(payload.get("source") or "").strip()
    if not source.startswith(("http://", "https://")):
        raise ResolverError("VOE did not give a stream link.")
    urls = [source]
    for item in payload.get("fallback") or []:
        if isinstance(item, str):
            candidate = item
        elif isinstance(item, dict):
            candidate = str(item.get("file") or item.get("url") or item.get("src") or "")
        else:
            continue
        candidate = urljoin(page_url, candidate.strip())
        if candidate.startswith(("http://", "https://")) and candidate not in urls:
            urls.append(candidate)

    subtitles: List[Dict[str, str]] = []
    for cap in payload.get("captions") or []:
        if not isinstance(cap, dict):
            continue
        url = str(cap.get("file") or cap.get("url") or cap.get("src") or "").strip()
        url = urljoin(page_url, url)
        if not url.startswith(("http://", "https://")):
            continue
        code = _iso2(cap.get("language") or cap.get("lang") or cap.get("label"))
        subtitles.append(
            {
                "language": str(cap.get("label") or code),
                "iso_code": code,
                "url": url,
            }
        )
    return {"urls": urls, "subtitles": subtitles, "quality": "Auto"}


def _sto_slugify(text: str) -> str:
    text = (text or "").lower()
    for old, new in (
        ("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"),
        ("é", "e"), ("è", "e"), ("ê", "e"), ("á", "a"), ("à", "a"),
        ("â", "a"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n"),
        ("ç", "c"), ("š", "s"), ("ž", "z"),
    ):
        text = text.replace(old, new)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


async def _sto_show_info(
    client: httpx.AsyncClient, slug: str, title: str, year: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Open one show page and accept it only when title and year fit."""
    try:
        resp = await client.get("%s/serie/%s" % (STO_BASE, slug), headers=_sto_headers(), timeout=15)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    soup = BeautifulSoup(resp.text, "html.parser")
    h1 = soup.find("h1")
    name = " ".join(h1.get_text(" ", strip=True).split()) if h1 else ""
    if not name:
        return None
    years = re.findall(r'href="/jahr/(\d{4})"', resp.text)
    show_year = int(years[0]) if years else 0
    if year and show_year:
        try:
            if abs(show_year - int(year)) > 1:
                return None
        except ValueError:
            pass
    if not _page_matches({"title": name, "year": show_year or None}, title, year):
        return None
    return {"slug": slug, "title": name, "year": show_year or None}


async def _sto_find_show(
    client: httpx.AsyncClient, title: str, year: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Find the s.to show page for a title."""
    want = _norm(title)
    ranked: List[Tuple[int, str]] = []
    seen = set()

    def add(slug: str, name: str, bonus: int = 0) -> None:
        slug = (slug or "").strip("/")
        if not slug or "/" in slug or slug in seen:
            return
        seen.add(slug)
        score = _score({"title": name}, want, None) + bonus
        if name and _norm(name) == want:
            score += 4
        if score <= 0:
            score = 1
        ranked.append((score, slug))

    for variant in (_sto_slugify(title), _sto_slugify(title.replace("&", "und"))):
        add(variant, title, 2)

    try:
        resp = await client.get(
            "%s/api/search/suggest" % STO_BASE,
            params={"term": title},
            headers={**_sto_headers(), "Accept": "application/json"},
            timeout=12,
        )
        if resp.status_code == 200:
            for row in (resp.json().get("shows") or [])[:15]:
                if isinstance(row, dict) and str(row.get("url") or "").startswith("/serie/"):
                    add(str(row["url"])[len("/serie/"):], str(row.get("name") or ""))
    except (httpx.HTTPError, ValueError):
        pass

    try:
        resp = await client.get("%s/suche" % STO_BASE, params={"term": title}, headers=_sto_headers(), timeout=15)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for anchor in soup.select('a[href^="/serie/"]'):
                slug = str(anchor.get("href") or "")[len("/serie/"):].strip("/")
                if not slug or "/" in slug:
                    continue
                text = " ".join(anchor.get_text(" ", strip=True).split())
                if not text:
                    img = anchor.find("img")
                    text = str(img.get("alt") or "") if img else ""
                if re.search(r"S\d+\s*·\s*E\d+", text):
                    continue
                add(slug, text)
    except httpx.HTTPError:
        pass

    ranked.sort(key=lambda item: item[0], reverse=True)
    for _, slug in ranked[:6]:
        info = await _sto_show_info(client, slug, title, year)
        if info:
            return info
    return None


async def _sto_episode_links(
    client: httpx.AsyncClient, slug: str, season: int, episode: int
) -> Tuple[str, List[Dict[str, str]], str]:
    url = "%s/serie/%s/staffel-%d/episode-%d" % (STO_BASE, slug, season, episode)
    try:
        resp = await client.get(url, headers=_sto_headers(), timeout=15)
    except httpx.HTTPError:
        return url, [], ""
    if resp.status_code != 200:
        return url, [], ""
    soup = BeautifulSoup(resp.text, "html.parser")
    csrf = ""
    form_token = soup.find("input", attrs={"name": "_token"})
    if form_token:
        csrf = str(form_token.get("value") or "")
    if not csrf:
        meta = soup.find("meta", attrs={"name": "csrf-token"})
        if meta:
            csrf = str(meta.get("content") or "")
    links: List[Dict[str, str]] = []
    for el in soup.select("[data-play-url]"):
        play_url = str(el.get("data-play-url") or "")
        if not play_url.startswith("/"):
            continue
        links.append(
            {
                "provider": str(el.get("data-provider-name") or "").strip(),
                "language": str(el.get("data-language-label") or "").strip(),
                "play_url": play_url,
            }
        )
    return url, links, csrf


def _sto_lang_match(label: str, lang: str) -> bool:
    low = (label or "").lower()
    if lang == "en":
        return low.startswith(("engl", "english")) or low == "en"
    return low.startswith(("deutsch", "german")) or low == "de"


def _sto_rank_links(links: List[Dict[str, str]], lang: str) -> List[Dict[str, str]]:
    def key(item: Dict[str, str]) -> Tuple[int, int]:
        provider = item.get("provider", "").lower()
        if "voe" in provider:
            provider_rank = 0
        elif "vidoza" in provider:
            provider_rank = 1
        else:
            provider_rank = 2
        lang_rank = 0 if _sto_lang_match(item.get("language", ""), lang) else 1
        return (lang_rank, provider_rank)

    return sorted(links, key=key)


def _sto_js_redirect(html: str, base: str) -> str:
    """Redirect target in a small JS page, ignoring the site itself."""
    own_host = (urlparse(STO_BASE).hostname or "").lower()
    for pattern in (
        r"window\.location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
        r"window\.location\.replace\(\s*['\"]([^'\"]+)['\"]",
        r"location\.href\s*=\s*['\"]([^'\"]+)['\"]",
        r"<meta[^>]+http-equiv=['\"]refresh['\"][^>]+url=([^'\">\s]+)",
    ):
        for match in re.finditer(pattern, html or "", re.I):
            target = urljoin(base, match.group(1).strip())
            host = (urlparse(target).hostname or "").lower()
            if (
                target.startswith(("http://", "https://"))
                and host
                and host != own_host
                and not host.endswith("." + own_host)
            ):
                return target
    return ""


async def _sto_play_target(
    client: httpx.AsyncClient, play_url: str, referer: str, csrf: str = ""
) -> Optional[str]:
    """Follow one s.to /r link to the host embed URL (without loading the host)."""
    url = urljoin(STO_BASE + "/", play_url)
    headers = {**_sto_headers(), "Referer": referer}
    try:
        resp = await client.get(url, headers=headers, follow_redirects=False, timeout=15)
    except httpx.HTTPError:
        return None
    location = resp.headers.get("location") or ""
    if resp.status_code < 400 and not location.startswith(("http://", "https://")):
        location = _sto_js_redirect(resp.text, str(resp.url))
    if not location.startswith(("http://", "https://")) and csrf:
        # /r first answers with an iframe bridge. The page's player-prepare
        # form posts the token back to /r and the answer carries the host URL.
        token = parse_qs(urlparse(url).query).get("t", [""])[0]
        if token:
            try:
                post = await client.post(
                    STO_BASE + "/r",
                    data={"_token": csrf, "t": token},
                    headers={
                        **headers,
                        "Origin": STO_BASE,
                        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    },
                    follow_redirects=False,
                    timeout=15,
                )
            except httpx.HTTPError:
                post = None
            if post is not None:
                location = post.headers.get("location") or ""
                if not location.startswith(("http://", "https://")) and post.text:
                    location = _sto_js_redirect(post.text, str(post.url))
    if not location.startswith(("http://", "https://")):
        return None
    return location


async def resolve_sto(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    season: int = 1,
    episode: int = 1,
    lang: str = "de",
    direct: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Stream links from s.to (serienstream.to) for one series episode."""
    tmdb_language = _tmdb_language(lang)
    info = await _tmdb_tv(direct or client, tmdb_id, title, year, tmdb_language)
    if not title.strip():
        title = str(info.get("name") or "")
    if not year and info.get("first_air_date"):
        year = str(info["first_air_date"])[:4] or None
    if not title.strip():
        raise ResolverError("The series title is missing.")
    preferred = "en" if (lang or "").strip().lower().startswith("en") else "de"
    label = "%s%s" % (title, " (%s)" % year if year else "")

    # s.to lists German titles. Ask TMDB for the German title too, so both page
    # languages find the s.to page, and try the given/localized names as well.
    names: List[str] = []
    tmdb_no = tmdb_id.strip() if tmdb_id.strip().isdigit() else str(info.get("id") or "")
    if tmdb_no.isdigit():
        if tmdb_language == "de-DE":
            german = str(info.get("name") or "").strip()
        else:
            de_info = await _tmdb_tv(direct or client, tmdb_no, language="de-DE")
            german = str(de_info.get("name") or "").strip()
        if german:
            names.append(german)
    for name in (title, str(info.get("name") or ""), str(info.get("original_name") or "")):
        low = name.strip()
        if low and low not in names:
            names.append(low)

    show = None
    for name in names:
        show = await _sto_find_show(client, name, year)
        if show:
            break
    if not show:
        raise ResolverError('s.to has no series that matches "%s".' % label)

    ep_url, links, csrf = await _sto_episode_links(client, show["slug"], season, episode)
    if not links:
        raise ResolverError(
            's.to has no season %d episode %d for "%s".' % (season, episode, show["title"] or title)
        )

    rejected: List[str] = []
    for link in _sto_rank_links(links, preferred):
        provider = link.get("provider") or "Unknown"
        target = await _sto_play_target(client, link["play_url"], ep_url, csrf)
        if not target:
            rejected.append(provider)
            continue
        host = (urlparse(target).hostname or "").lower()
        if "voe" not in provider.lower() and "voe" not in host:
            rejected.append(provider)
            continue
        try:
            stream = await _voe_stream(client, target)
        except ResolverError as exc:
            log.info("s.to %s link failed: %s", provider, exc)
            rejected.append(provider)
            continue
        playable = []
        for url in stream["urls"]:
            playable.append(
                {
                    "url": url,
                    "quality": stream["quality"],
                    "type": "hls" if ".m3u8" in url.lower() else "mp4",
                    "server": "s.to (VOE)",
                    "headers": {"User-Agent": USER_AGENT, "Referer": STO_BASE + "/"},
                }
            )
        return {
            "title": show["title"] or title,
            "year": show["year"] or year,
            "type": "tv",
            "source": "sto",
            "sto_slug": show["slug"],
            "play_page": ep_url,
            "season": season,
            "episode": episode,
            "episode_title": "",
            "language": link.get("language") or "",
            "provider": provider,
            "playable_urls": playable,
            "subtitles": stream["subtitles"],
        }

    hint = ""
    if rejected:
        hint = " (tried: %s; only VOE links can be resolved)" % ", ".join(sorted(set(rejected)))
    raise ResolverError(
        's.to has no playable stream for "%s" season %d episode %d right now%s.'
        % (label, season, episode, hint)
    )


# ---------------------------------------------------------------------------
# Torrent (Torrentio over web + WebTorrent P2P in the browser)
# ---------------------------------------------------------------------------

_TORRENT_EN_FLAGS = {"🇬🇧", "🇺🇸", "🇦🇺", "🇨🇦", "🇳🇿", "🇮🇪"}
_TORRENT_DE_FLAGS = {"🇩🇪"}
# Quality order for browser streaming: 1080p is the best balance of picture and
# start speed, 4K releases are mostly huge HEVC/HDR files browsers cannot play.
_TORRENT_QUALITY_PREFERENCE = {"1080p": 5, "720p": 4, "4K": 3, "480p": 2, "SD": 1}
_TORRENT_QUALITY_VALUES = {"4K": 2160, "1080p": 1080, "720p": 720, "480p": 480, "SD": 0}
# WebTorrent in a browser only reaches WebRTC peers through WSS trackers.
TORRENT_WSS_TRACKERS = (
    "wss://tracker.openwebtorrent.com",
    "wss://tracker.webtorrent.dev",
    "wss://tracker.novage.com.ua:443/announce",
)


def _torrentio_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9,de;q=0.8",
    }


def _torrent_size_mb(label: str) -> float:
    """Size such as '1.85 GB' in megabytes; 0 when unknown."""
    match = re.search(r"([\d.]+)\s*([KMGT]?B)", label or "", re.I)
    if not match:
        return 0.0
    try:
        value = float(match.group(1))
    except ValueError:
        return 0.0
    factor = {
        "KB": 1.0 / 1024.0,
        "MB": 1.0,
        "GB": 1024.0,
        "TB": 1024.0 * 1024.0,
    }.get(match.group(2).upper(), 0.0)
    return value * factor


def _torrent_parse(stream: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Fields the torrent ranker needs from one Torrentio stream record."""
    if not isinstance(stream, dict):
        return None
    info_hash = str(stream.get("infoHash") or "").strip().lower()
    direct_url = str(stream.get("url") or "").strip()
    if not info_hash and direct_url.startswith("magnet:"):
        match = re.search(r"xt=urn:btih:([0-9a-fA-F]{40})", direct_url)
        if match:
            info_hash = match.group(1).lower()
        direct_url = ""
    if not re.fullmatch(r"[0-9a-f]{40}", info_hash):
        info_hash = ""
    if direct_url and not direct_url.startswith(("http://", "https://")):
        direct_url = ""
    if direct_url:
        host = (urlparse(direct_url).hostname or "").lower()
        if not _public_host(host):
            direct_url = ""
    if not info_hash and not direct_url:
        return None

    name = str(stream.get("name") or "")
    title = str(stream.get("title") or "")
    hints = stream.get("behaviorHints") if isinstance(stream.get("behaviorHints"), dict) else {}
    filename = str(hints.get("filename") or "").strip()

    name_lines = [line.strip() for line in name.splitlines() if line.strip()]
    name_head = name_lines[0] if name_lines else ""
    # Debrid results that are not cached yet are labelled "[RD download]" and
    # friends; their links are not playable video, so they are dropped.
    uncached = bool(re.search(r"\[\s*[A-Za-z]{2,4}\s+download\s*\]", name_head, re.I))
    quality_text = " ".join(name_lines[1:]) if len(name_lines) > 1 else ""
    title_lines = [line.strip() for line in title.splitlines() if line.strip()]
    meta_index = next(
        (
            index
            for index, line in enumerate(title_lines)
            if "👤" in line or "💾" in line or "⚙️" in line
        ),
        -1,
    )
    if meta_index >= 0:
        release_lines = title_lines[:meta_index]
        meta_line = title_lines[meta_index]
        lang_text = " / ".join(title_lines[meta_index + 1:])
    else:
        flag_only = re.compile(r"^(?:[\U0001F1E6-\U0001F1FF]{2}\s*(?:/\s*)?)+$")
        release_lines = [line for line in title_lines if not flag_only.fullmatch(line)]
        meta_line = ""
        lang_text = " / ".join(line for line in title_lines if line not in release_lines)
    release = " ".join(release_lines).strip()
    if not filename:
        filename = release_lines[-1] if release_lines else release

    seeders_match = re.search(r"👤\s*([\d,]+)", meta_line or title)
    seeders = int(seeders_match.group(1).replace(",", "")) if seeders_match else 0
    size_match = re.search(r"💾\s*([\d.]+\s*[KMGT]?B)", meta_line or title)
    size_text = re.sub(r"\s+", " ", size_match.group(1)).strip() if size_match else ""
    provider_match = re.search(r"⚙️\s*([^\n]+)", meta_line or title)
    provider = provider_match.group(1).strip() if provider_match else ""
    if not provider:
        provider = "Debrid" if direct_url else "P2P"

    trackers: List[str] = []
    for source in stream.get("sources") or []:
        if isinstance(source, str) and source.startswith("tracker:"):
            value = source[len("tracker:"):].strip()
            if value.startswith(("http://", "https://", "udp://", "ws://", "wss://")):
                trackers.append(value)

    hay = " ".join((release, filename, quality_text, lang_text)).lower()
    quality_low = quality_text.lower()
    lang_low = lang_text.lower()
    flags = set(re.findall(r"[\U0001F1E6-\U0001F1FF]{2}", lang_text))
    multi_audio = (
        "multi audio" in lang_low
        or "dual audio" in lang_low
        or bool(re.search(r"(?:^|[^a-z0-9])(multi|dual)(?:[^a-z0-9]|$)", release.lower()))
    )
    german = "🇩🇪" in flags or bool(
        re.search(r"(?:^|[^a-z0-9])(german|deutsch)(?:[^a-z0-9]|$)", hay)
    )
    english = bool(flags & _TORRENT_EN_FLAGS) or bool(
        re.search(r"(?:^|[^a-z0-9])(english|eng)(?:[^a-z0-9]|$)", hay)
    )
    # Flags for other languages only, with no multi-audio tag, mean the file
    # is not in the wanted language.
    other_only = bool(flags) and not german and not english and not multi_audio

    if re.search(r"(?:^|[^a-z0-9])(2160p|4320p|4k|uhd)(?:[^a-z0-9]|$)", hay):
        quality = "4K"
    elif re.search(r"1080[pi]", hay):
        quality = "1080p"
    elif re.search(r"720p", hay):
        quality = "720p"
    elif re.search(r"480p", hay):
        quality = "480p"
    else:
        quality = "SD"

    cam = bool(
        re.search(
            r"(?:^|[^a-z0-9])(cam|camrip|hdcam|hdts|telesync|telecine|screener|dvdscr|scr)(?:[^a-z0-9]|$)",
            hay,
        )
    ) or bool(re.search(r"(?:^|[^a-z0-9])(ts|tc)(?:[^a-z0-9]|$)", quality_low))

    ext_match = re.search(r"\.([a-z0-9]{2,4})(?:\s|$|[)\]_])", filename.lower())
    ext = ext_match.group(1) if ext_match else ""
    if ext not in (
        "mp4", "m4v", "mkv", "avi", "webm", "mov", "ogv", "ts", "m2ts", "wmv", "flv",
    ):
        ext = ""
    if not ext:
        ext_match = re.search(
            r"\.(mp4|m4v|mkv|avi|webm|mov|ogv|ts|m2ts|wmv|flv)(?:[^a-z0-9]|$)", hay
        )
        ext = ext_match.group(1) if ext_match else ""

    if re.search(r"(?:^|[^a-z0-9])(x265|h\.?265|hevc)(?:[^a-z0-9]|$)", hay):
        codec = "hevc"
    elif re.search(r"(?:^|[^a-z0-9])av1(?:[^a-z0-9]|$)", hay):
        codec = "av1"
    elif re.search(r"(?:^|[^a-z0-9])(x264|h\.?264|avc)(?:[^a-z0-9]|$)", hay):
        codec = "h264"
    elif re.search(r"(?:^|[^a-z0-9])(xvid|divx)(?:[^a-z0-9]|$)", hay):
        codec = "xvid"
    else:
        codec = ""

    tenbit = bool(re.search(r"10\s*bit", hay))
    hdr = bool(
        re.search(
            r"(?:^|[^a-z0-9])(hdr|hdr10\+?|dolby\s*vision|dovi|dv)(?:[^a-z0-9]|$)",
            hay,
        )
    )
    try:
        file_idx = int(stream.get("fileIdx")) if stream.get("fileIdx") is not None else 0
    except (TypeError, ValueError):
        file_idx = 0

    return {
        "info_hash": info_hash,
        "direct_url": direct_url,
        "uncached": uncached,
        "file_idx": max(0, file_idx),
        "filename": filename,
        "release": release,
        "provider": provider,
        "seeders": seeders,
        "size_text": size_text,
        "size_mb": _torrent_size_mb(size_text),
        "trackers": trackers,
        "quality": quality,
        "cam": cam,
        "ext": ext,
        "codec": codec,
        "tenbit": tenbit,
        "hdr": hdr,
        "german": german,
        "english": english,
        "multi_audio": multi_audio,
        "other_only": other_only,
        "hay": hay,
    }


def _torrent_language_tier(item: Dict[str, Any], lang: str) -> int:
    """3 = explicit wanted language, 2 = multi-audio or unknown, 1 = other language named, 0 = other-only flags."""
    want_de = (lang or "").strip().lower().startswith("de")
    if want_de:
        if item["german"]:
            return 3
        if item["multi_audio"] or item["other_only"]:
            return 2 if item["multi_audio"] else 0
        return 1 if item["english"] else 2
    if item["english"]:
        return 3
    if item["multi_audio"] or item["other_only"]:
        return 2 if item["multi_audio"] else 0
    return 1 if item["german"] else 2


_TORRENT_ARTICLES = {"the", "a", "an", "der", "die", "das", "le", "la", "les", "el"}


def _torrent_title_match(item: Dict[str, Any], titles: List[str]) -> bool:
    """True when the release or file name starts with the wanted title."""
    hay = _norm("%s %s" % (item.get("release", ""), item.get("filename", "")))
    if not hay:
        return False
    tokens = hay.split()
    for title in titles:
        want = _norm(title)
        if not want:
            continue
        words = want.split()
        variants = [words]
        if len(words) > 1 and words[0] in _TORRENT_ARTICLES:
            variants.append(words[1:])
        for variant in variants:
            size = len(variant)
            for index in range(0, len(tokens) - size + 1):
                if tokens[index:index + size] != variant:
                    continue
                # "The Dark" is not a match for the show "Dark".
                if size == 1 and index > 0 and tokens[index - 1] in _TORRENT_ARTICLES:
                    continue
                return True
    return False


def _torrent_score(item: Dict[str, Any], lang: str) -> int:
    """Higher is better: language, then web-playable quality, then speed."""
    score = _torrent_language_tier(item, lang) * 25
    score += _TORRENT_QUALITY_PREFERENCE.get(item["quality"], 0) * 40
    ext = item["ext"]
    if ext in ("mp4", "m4v"):
        score += 60
    elif ext == "mkv":
        score += 10
    elif ext in ("webm", "mov", "ogv"):
        score += 20
    elif ext in ("avi", "wmv", "flv", "ts", "m2ts"):
        score -= 120
    else:
        score -= 10
    codec = item["codec"]
    if codec == "h264":
        score += 40
    elif codec == "hevc":
        score -= 60
    elif codec == "av1":
        score -= 25
    elif codec == "xvid":
        score -= 80
    if item["tenbit"]:
        score -= 20
    if item["hdr"]:
        score -= 15
    if "remux" in item["hay"]:
        score -= 30
    seeders = max(0, item["seeders"])
    if seeders:
        score += min(45, int(math.log10(seeders + 1) * 18))
    else:
        score -= 80
    size_mb = item["size_mb"]
    if size_mb:
        if size_mb > 25 * 1024:
            score -= 60
        elif size_mb > 12 * 1024:
            score -= 25
        elif size_mb < 250 and item["quality"] in ("1080p", "4K"):
            score -= 25
    if item.get("title_match"):
        score += 25
    if item["direct_url"]:
        score += 200
    return score


def _torrent_select(
    streams: List[Any], titles: List[str], lang: str, limit: int
) -> List[Dict[str, Any]]:
    """Pick the best torrents for the wanted language and quality tier."""
    parsed: List[Dict[str, Any]] = []
    for row in streams:
        item = _torrent_parse(row)
        if not item:
            continue
        if item["cam"] or item["uncached"]:
            continue
        if item["seeders"] <= 0 and not item["direct_url"]:
            continue
        item["title_match"] = _torrent_title_match(item, titles)
        item["lang_tier"] = _torrent_language_tier(item, lang)
        item["score"] = _torrent_score(item, lang)
        parsed.append(item)
    if not parsed:
        return []
    # Releases with the wanted title always beat unrelated releases with a
    # similar name; the latter stay only when nothing matches the title.
    matched = [item for item in parsed if item["title_match"]]
    if matched:
        parsed = matched
    tiers: Dict[int, List[Dict[str, Any]]] = {}
    for item in parsed:
        tiers.setdefault(item["lang_tier"], []).append(item)
    want_de = (lang or "").strip().lower().startswith("de")
    if want_de:
        # German audio first; multi-audio/unknown releases only when no German exists.
        pool = list(tiers[max(tiers)])
    else:
        # English, multi-audio and untagged releases share one pool; the
        # score ranks explicit English releases above the rest.
        pool = list(tiers.get(3, [])) + list(tiers.get(2, []))
        if not pool:
            pool = list(tiers.get(1, [])) or list(tiers.get(0, []))

    # Choose one quality tier (1080p, 720p, 4K, 480p, SD). Lower tiers stay as
    # fallbacks; a higher tier than the chosen one is left out so the page
    # (which sorts by quality) cannot jump back to a heavier file.
    best_pref = max(_TORRENT_QUALITY_PREFERENCE.get(item["quality"], 0) for item in pool)
    best_quality = next(
        quality
        for quality, pref in _TORRENT_QUALITY_PREFERENCE.items()
        if pref == best_pref and any(item["quality"] == quality for item in pool)
    )
    ceiling = _TORRENT_QUALITY_VALUES.get(best_quality, 0)
    allowed = [
        item
        for item in pool
        if _TORRENT_QUALITY_VALUES.get(item["quality"], 0) <= ceiling
    ]
    allowed.sort(
        key=lambda item: (item["title_match"], item["score"], item["seeders"]),
        reverse=True,
    )
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in allowed:
        key = item["info_hash"] or item["direct_url"]
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _torrent_api_error(streams: List[Any]) -> str:
    """Error message when Torrentio returned only an error record (bad debrid key)."""
    if not streams:
        return ""
    messages: List[str] = []
    for row in streams:
        if not isinstance(row, dict):
            return ""
        name = str(row.get("name") or "")
        title = str(row.get("title") or "")
        if row.get("infoHash") or "👤" in title or "💾" in title:
            return ""
        if not re.search(
            r"\b(error|invalid|expired|unauthorized|failed|denied)\b", name + " " + title, re.I
        ):
            return ""
        text = " ".join(title.split()) or " ".join(name.split())
        if text:
            messages.append(text)
    return messages[0][:200] if messages else ""


def _torrent_magnet(item: Dict[str, Any]) -> str:
    """Magnet URI with the indexer trackers plus public WebTorrent WSS trackers."""
    name = item.get("filename") or item.get("release") or item["info_hash"]
    parts = ["xt=urn:btih:" + item["info_hash"], "dn=" + quote(name, safe="")]
    trackers: List[str] = []
    for tracker in list(item.get("trackers") or []) + list(TORRENT_WSS_TRACKERS):
        if tracker not in trackers:
            trackers.append(tracker)
    for tracker in trackers:
        parts.append("tr=" + quote(tracker, safe=""))
    return "magnet:?" + "&".join(parts)


def _torrentio_stream_path(
    imdb_id: str, media_type: str, season: int, episode: int
) -> str:
    if media_type == "tv":
        return "series/%s:%d:%d" % (imdb_id, season, episode)
    return "movie/%s" % imdb_id


async def _torrentio_json(
    client: httpx.AsyncClient, url: str, deadline: float
) -> Dict[str, Any]:
    """GET a Torrentio stream list. Retry once on a short server/network error."""
    headers = _torrentio_headers()
    last_error = "Torrentio took too long to answer."
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            break
        try:
            resp = await client.get(url, headers=headers, timeout=min(10.0, remaining))
        except httpx.HTTPError as exc:
            last_error = "Torrentio did not answer: %s" % exc
            if attempt == 0:
                await asyncio.sleep(0.3)
            continue
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                raise ResolverError("Torrentio returned an unexpected answer.") from exc
            if isinstance(data, dict):
                return data
            raise ResolverError("Torrentio returned an unexpected answer.")
        if resp.status_code == 429 or resp.status_code >= 500:
            last_error = "Torrentio returned HTTP %d." % resp.status_code
            if attempt == 0:
                await asyncio.sleep(0.4)
            continue
        raise ResolverError("Torrentio returned HTTP %d." % resp.status_code)
    raise ResolverError(last_error)


async def resolve_torrent(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    season: int = 1,
    episode: int = 1,
    media_type: str = "movie",
    lang: str = "en",
    direct: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Rank Torrentio torrents by language, quality and web-playable speed."""
    brand = "Torrent"
    deadline = time.monotonic() + TORRENT_BUDGET_SECONDS
    tmdb_lang = _tmdb_language(lang)
    tmdb_no = tmdb_id.strip()
    fetch = _tmdb_tv if media_type == "tv" else _tmdb_movie
    title_key = "name" if media_type == "tv" else "title"
    original_key = "original_name" if media_type == "tv" else "original_title"
    info: Dict[str, Any] = {}
    if not tmdb_no.isdigit() or not title.strip() or not (year or "").strip():
        info = await fetch(
            direct or client, tmdb_no if tmdb_no.isdigit() else "", title, year, tmdb_lang
        )
        if not tmdb_no.isdigit():
            tmdb_no = str(info.get("id") or "").strip()
        if not title.strip():
            title = str(info.get(title_key) or info.get(original_key) or "").strip()
        if not (year or "").strip():
            date_key = "first_air_date" if media_type == "tv" else "release_date"
            year = str(info.get(date_key) or "")[:4] or None
    if not tmdb_no.isdigit():
        raise ResolverError("%s needs a TMDB ID, or a title that TMDB knows." % brand)
    external = info.get("external_ids") if isinstance(info.get("external_ids"), dict) else {}
    imdb_id = str(external.get("imdb_id") or info.get("imdb_id") or "").strip()
    if not imdb_id:
        # The page sends a TMDB ID: one cached TMDB call gives the IMDb ID.
        info = await fetch(direct or client, tmdb_no, title, year, tmdb_lang)
        external = info.get("external_ids") if isinstance(info.get("external_ids"), dict) else {}
        imdb_id = str(external.get("imdb_id") or info.get("imdb_id") or "").strip()
    label = "%s%s" % (title.strip() or "TMDB %s" % tmdb_no, " (%s)" % year if year else "")
    if not re.fullmatch(r"tt\d{5,10}", imdb_id):
        raise ResolverError('%s has no IMDb match for "%s".' % (brand, label))

    path = _torrentio_stream_path(imdb_id, media_type, season, episode)
    config = ""
    if TORRENTIO_DEBRID:
        config = "/" + TORRENTIO_DEBRID.replace("|", "%7C")
        if "debridoptions=" not in TORRENTIO_DEBRID:
            # Cached debrid files only; uncached download links are not playable.
            config += "%7Cdebridoptions=nodownloadlinks"
    payload = await _torrentio_json(
        client, "%s%s/stream/%s.json" % (TORRENTIO_BASE, config, path), deadline
    )
    raw_streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
    api_error = _torrent_api_error(raw_streams)
    if api_error:
        raise ResolverError("%s: %s" % (brand, api_error))

    titles: List[str] = []
    for value in (title, info.get(title_key), info.get(original_key)):
        text = str(value or "").strip()
        if text and text not in titles:
            titles.append(text)
    chosen = _torrent_select(raw_streams, titles, lang, TORRENT_MAX_RESULTS)
    if not chosen:
        raise ResolverError('%s has no playable torrent for "%s" right now.' % (brand, label))

    playable: List[Dict[str, Any]] = []
    want_de = (lang or "").strip().lower().startswith("de")
    for item in chosen:
        if item["lang_tier"] >= 2:
            language = "de" if want_de else "en"
        else:
            language = (
                "de" if item["german"]
                else ("en" if item["english"] else ("multi" if item["multi_audio"] else ""))
            )
        entry: Dict[str, Any] = {
            "url": "",
            "quality": item["quality"],
            "type": "torrent",
            "server": "Torrent" + (" · " + item["provider"] if item["provider"] else ""),
            "language": language,
            "seeders": item["seeders"],
            "size": item["size_text"],
            "filename": item["filename"],
            "info_hash": item["info_hash"],
            "file_idx": item["file_idx"],
            "headers": {"User-Agent": USER_AGENT},
        }
        if item["direct_url"]:
            entry["url"] = item["direct_url"]
            entry["type"] = (
                "hls"
                if urlparse(item["direct_url"]).path.lower().endswith(".m3u8")
                else "mp4"
            )
        else:
            entry["url"] = _torrent_magnet(item)
        playable.append(entry)

    page_title = str(
        info.get(title_key) or info.get(original_key) or title or ""
    ).strip() or ("TMDB %s" % tmdb_no)
    page_year = str(
        info.get("first_air_date" if media_type == "tv" else "release_date") or year or ""
    )[:4]
    result: Dict[str, Any] = {
        "title": page_title,
        "year": page_year,
        "type": media_type,
        "source": "torrent",
        "tmdb_id": tmdb_no,
        "imdb_id": imdb_id,
        "play_page": "%s/stream/%s" % (TORRENTIO_BASE, path),
        "playable_urls": playable,
        "subtitles": [],
    }
    if media_type == "tv":
        result.update({"season": season, "episode": episode, "episode_title": ""})
    return result


def _tmdb_language(lang: Any) -> str:
    """TMDB language tag for the page's global language (EN / GER)."""
    return "de-DE" if str(lang or "").strip().lower().startswith("de") else "en-US"


async def _tmdb_search(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str],
    media_type: str = "movie",
    language: str = "en-US",
) -> str:
    """TMDB ID for a title, when the caller did not send one."""
    if not (TMDB_API_KEY and title):
        return ""
    tv = media_type == "tv"
    key = "tmdb:%s:search:%s|%s|%s" % (media_type, _norm(title), year or "", language)
    if key in tmdb_cache:
        return str(tmdb_cache[key] or "")
    name_keys = ("name", "original_name") if tv else ("title", "original_title")

    async def search(lang: str) -> Optional[List[Dict[str, Any]]]:
        params: Dict[str, str] = {
            "api_key": TMDB_API_KEY,
            "query": title,
            "language": lang,
        }
        if year:
            params["first_air_date_year" if tv else "year"] = year
        try:
            resp = await client.get("%s/search/%s" % (TMDB_BASE, media_type), params=params)
            rows = resp.json().get("results") or []
        except (httpx.HTTPError, ValueError):
            return None
        return rows if isinstance(rows, list) else []

    def match(rows: List[Dict[str, Any]]) -> str:
        want = _norm(title)
        for row in rows:
            if any(_norm(row.get(k) or "") == want for k in name_keys):
                return str(row.get("id") or "")
        return ""

    rows = await search(language)
    found = ""
    if rows is not None:
        found = match(rows)
        if not found:
            # The caller may send the title in the other page language. Try
            # TMDB in the other language before giving up.
            other = "en-US" if language != "en-US" else "de-DE"
            alt_rows = await search(other)
            if alt_rows is None:
                rows = None  # incomplete search: do not cache an empty answer
            else:
                found = match(alt_rows)
    if rows is not None:
        tmdb_cache[key] = found
    return found


async def _tmdb_record(
    client: httpx.AsyncClient,
    media_type: str,
    tmdb_id: str,
    title: str = "",
    year: Optional[str] = None,
    language: str = "en-US",
    append: str = "",
) -> Dict[str, Any]:
    """One cached TMDB movie or series record. Empty when it is not available."""
    if not TMDB_API_KEY:
        return {}
    kind = "tv" if media_type == "tv" else "movie"
    tmdb_id = (tmdb_id or "").strip()
    if not tmdb_id.isdigit():
        tmdb_id = await _tmdb_search(client, title, year, kind, language)
        if not tmdb_id:
            return {}
    key = "tmdb:%s:%s:%s" % (kind, language, tmdb_id)
    if key in tmdb_cache:
        return tmdb_cache[key]
    params: Dict[str, Any] = {"api_key": TMDB_API_KEY, "language": language}
    if append:
        params["append_to_response"] = append
    try:
        resp = await client.get("%s/%s/%s" % (TMDB_BASE, kind, tmdb_id), params=params)
        data = resp.json() if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        data = {}
    tmdb_cache[key] = data
    return data


async def _tmdb_movie(
    client: httpx.AsyncClient,
    tmdb_id: str,
    title: str = "",
    year: Optional[str] = None,
    language: str = "en-US",
) -> Dict[str, Any]:
    """Title, runtime and IMDb ID from TMDB. Empty when it is not available."""
    return await _tmdb_record(
        client, "movie", tmdb_id, title, year, language, append="external_ids"
    )


async def _tmdb_tv(
    client: httpx.AsyncClient,
    tmdb_id: str,
    title: str = "",
    year: Optional[str] = None,
    language: str = "en-US",
) -> Dict[str, Any]:
    """Series name, seasons and IMDb ID from TMDB. Empty when it is not available."""
    return await _tmdb_record(
        client, "tv", tmdb_id, title, year, language, append="external_ids"
    )


async def _tmdb_identify(
    client: httpx.AsyncClient,
    direct: Optional[httpx.AsyncClient],
    media_type: str,
    tmdb_id: str,
    title: str,
    year: Optional[str],
    language: str,
) -> Tuple[str, str, Optional[str], Dict[str, Any]]:
    """Fill a missing TMDB ID, title or year from TMDB for a resolver."""
    fetch = _tmdb_tv if media_type == "tv" else _tmdb_movie
    title_key = "name" if media_type == "tv" else "title"
    tmdb_no = (tmdb_id or "").strip()
    info: Dict[str, Any] = {}
    if not tmdb_no.isdigit() or not title.strip() or not (year or "").strip():
        info = await fetch(
            direct or client, tmdb_no if tmdb_no.isdigit() else "", title, year, language
        )
        if not tmdb_no.isdigit():
            tmdb_no = str(info.get("id") or "").strip()
        if not title.strip():
            title = str(info.get(title_key) or "").strip()
        if not (year or "").strip():
            date_key = "first_air_date" if media_type == "tv" else "release_date"
            year = str(info.get(date_key) or "")[:4] or None
    return tmdb_no, title, year, info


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
    if year and year.isdigit() and str(row.get("year") or "").isdigit():
        diff = abs(int(row["year"]) - int(year))
        s += 3 if diff == 0 else (1 if diff == 1 else -2)
    return s


def _candidates(
    results: List[Dict[str, Any]], title: str, year: Optional[str], imdb_id: str = ""
) -> List[Dict[str, Any]]:
    """Order search results by fit. A LookMovie slug begins with the IMDb ID."""
    want = _norm(title)
    if not want:
        return []
    digits = imdb_id.replace("tt", "", 1)
    ranked: List[Tuple[int, Dict[str, Any]]] = []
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


def _page_matches(info: Dict[str, Any], title: str, year: Optional[str]) -> bool:
    """Check the title and year on the LookMovie film record."""
    page_title = _norm(info.get("title") or "")
    want = _norm(title)
    if page_title and page_title != want and want not in page_title:
        return False
    got_year = str(info.get("year") or "")
    if year and year.isdigit() and got_year.isdigit() and abs(int(got_year) - int(year)) > 1:
        return False
    return True


async def _lookmovie_title(
    client: httpx.AsyncClient,
    title: str,
    info: Dict[str, Any],
    tmdb_id: str,
    year: Optional[str],
    media_type: str,
    language: str,
) -> str:
    """English title for LookMovie (it lists English titles), via TMDB."""
    tmdb_no = tmdb_id.strip() if tmdb_id.strip().isdigit() else str(info.get("id") or "")
    fetch = _tmdb_tv if media_type == "tv" else _tmdb_movie
    title_key = "name" if media_type == "tv" else "title"
    if tmdb_no.isdigit():
        english = str(info.get(title_key) or "").strip() if language == "en-US" else ""
        if not english:
            en_info = await fetch(client, tmdb_no, "", year, "en-US")
            english = str(en_info.get(title_key) or "").strip()
        if english:
            return english
    if title.strip():
        return title.strip()
    return str(info.get(title_key) or "").strip()


async def resolve_movie(
    client: httpx.AsyncClient,
    title: str,
    year: Optional[str] = None,
    tmdb_id: str = "",
    direct: Optional[httpx.AsyncClient] = None,
    language: str = "en-US",
) -> Dict[str, Any]:
    info = await _tmdb_movie(direct or client, tmdb_id, title, year, language)
    title = await _lookmovie_title(
        direct or client, title, info, tmdb_id, year, "movie", language
    )
    if not year and info.get("release_date"):
        year = str(info["release_date"])[:4] or None
    if not title:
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
                log.warning("Skip %s: stream is %.0f min, TMDB says %d min", slug, minutes, runtime)
                rejected.append(
                    "the file runs %s, not %s"
                    % (_minutes_label(minutes), _minutes_label(runtime))
                )
                continue

        ordered, subtitles = _stream_payload(page)
        if not ordered:
            raise ResolverError("LookMovie has no stream for this movie right now.")

        return {
            "title": page.get("title") or match.get("title") or title,
            "year": page.get("year") or match.get("year"),
            "type": "movie",
            "lookmovie_slug": slug,
            "play_page": "%s/movies/play/%s" % (LOOKMOVIE_BASE, slug),
            "playable_urls": _playable_urls(ordered),
            "subtitles": subtitles,
        }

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
    language: str = "en-US",
) -> Dict[str, Any]:
    info = await _tmdb_tv(direct or client, tmdb_id, title, year, language)
    title = await _lookmovie_title(
        direct or client, title, info, tmdb_id, year, "tv", language
    )
    if not year and info.get("first_air_date"):
        year = str(info["first_air_date"])[:4] or None
    if not title:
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

        return {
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

    if rejected:
        raise ResolverError(
            'LookMovie has no real series for "%s". What it lists does not fit: %s.'
            % (label, "; ".join(rejected))
        )
    raise ResolverError('LookMovie has no close match for "%s".' % label)


def _cache_key(
    tmdb_id: str,
    title: str,
    year: str,
    media_type: str = "movie",
    season: int = 1,
    episode: int = 1,
    source: str = "lookmovie",
    lang: str = "",
) -> str:
    prefix = "syco23:%s:resolve" % source
    extra = ":%s" % lang if lang else ""
    if media_type == "tv":
        if tmdb_id:
            return "%s:tv:%s:s%de%d%s" % (prefix, tmdb_id, season, episode, extra)
        return "%s:tv:%s|%s|s%de%d%s" % (
            prefix, _norm(title), year or "", season, episode, extra
        )
    if tmdb_id:
        return "%s:%s%s" % (prefix, tmdb_id, extra)
    return "%s:%s|%s%s" % (prefix, _norm(title), year or "", extra)
