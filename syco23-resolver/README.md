# SYCO23 — LookMovie Stream Resolver

FastAPI app that turns a movie title or a series episode (season and episode
number, or a TMDB ID) into a real stream from Torrent, LookMovie, Skonflix,
s.to, WatchLuna, Koddo or StreamXTV. It imports the shared modules
`../api/_resolvers.py` and `../api/_backend_shared.py`, the same files the
Vercel function uses. It also serves the frontend, so the page and the stream
calls share one origin.

## Why run it at home

LookMovie blocks server networks at times, including Vercel's (HTTP 403). If
the deployed backend gets that error, run this app on your own computer and
open the page from it.

On a server network, set `LOOKMOVIE_PROXY=http://user:pass@host:port` (also
`LOOKMOVIE_PROXY` in `.env`, `socks5://` works too). LookMovie's stream CDN only
accepts links from the IP that resolved them, so the same proxy is used for the
LookMovie API and for the stream. The exit IP must stay the same for a whole
playback.

To require a shared access token on `/resolve/lookmovie` and `/stream/proxy`,
set `ACCESS_TOKEN` (in `.env` or the environment). The page then asks for the
token once and saves it in the browser. Leave it unset to keep the local
resolver open.

## Quick start with Docker

1. Install Docker Desktop and start it.
2. Put your TMDB key in a file named `.env` next to `docker-compose.yml`:

   ```
   TMDB_API_KEY=your_key_here
   ```

   You can copy `.env.example` and edit it.
3. Start the app:

   ```bash
   cd syco23-resolver
   docker compose up --build
   ```

4. Open <http://localhost:8000> in your browser.
5. Search for a title or pick a genre chip to browse. Pick a source in the top
   bar (LookMovie, Skonflix, s.to, WatchLuna, Koddo or StreamXTV) and the
   language (EN or GER). Pick a movie
   and press **Play stream**. Or pick a series, choose a season and an episode,
   and press **Play stream**.

The page comes from `../public` and is mounted read-only into the container, so
page edits show up after a reload. The Compose file builds from the repository
root so the image can copy the shared modules.

## Quick start without Docker

You need Python 3.10 or newer.

```bash
cd syco23-resolver
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# set the key for this shell
# Windows PowerShell: $env:TMDB_API_KEY="your_key_here"
export TMDB_API_KEY=your_key_here

uvicorn app:app --host 0.0.0.0 --port 8000
```

Then open <http://localhost:8000>.

## Endpoints

- `GET /` — the movie and series page
- `GET /health` — health check
- `GET /api/tmdb/<path>?lang=de` — TMDB proxy (keeps the API key on this machine); `lang=en|de` sets the TMDB language to `en-US` / `de-DE`
- `GET /resolve/lookmovie?title=Fight%20Club&year=1999&tmdb_id=550&lang=en` — resolve movie streams
- `GET /resolve/lookmovie?title=Breaking%20Bad&year=2008&type=tv&season=1&episode=1&lang=en` — resolve a series episode
- `GET /resolve/skonflix?tmdb_id=550&type=movie&lang=en` — resolve through Skonflix (movie)
- `GET /resolve/skonflix?tmdb_id=1396&type=tv&season=1&episode=1&lang=en` — resolve through Skonflix (series episode)
- `GET /resolve/sto?title=Dark&year=2017&season=1&episode=1&lang=de` — resolve through s.to (series only)
- `GET /resolve/watchluna?tmdb_id=550&type=movie&lang=en` — resolve through WatchLuna (movie)
- `GET /resolve/watchluna?tmdb_id=1396&type=tv&season=1&episode=1&lang=en` — resolve through WatchLuna (series episode)
- `GET /resolve/koddo?tmdb_id=550&type=movie&lang=de` — resolve through Koddo (movie)
- `GET /resolve/koddo?title=Breaking%20Bad&year=2008&type=tv&season=1&episode=1&lang=de` — resolve through Koddo (series episode)
- `GET /resolve/streamxtv?tmdb_id=550&type=movie&lang=en` — resolve through StreamXTV (movie)
- `GET /resolve/streamxtv?title=Breaking%20Bad&year=2008&type=tv&season=1&episode=1&lang=en` — resolve through StreamXTV (series episode)
- `GET /resolve/torrent?tmdb_id=550&title=Fight%20Club&year=1999&type=movie&lang=en` — resolve the best torrent (movie)
- `GET /resolve/torrent?tmdb_id=1396&title=Breaking%20Bad&year=2008&type=tv&season=1&episode=1&lang=de` — resolve the best torrent (series episode)
- `GET /stream/proxy?url=<cdn url>` — stream proxy (see below)
- `DELETE /cache/clear` — drop cached stream links

A successful answer looks like this:

```json
{
  "status": "success",
  "title": "Fight Club",
  "year": 1999,
  "playable_urls": [
    {
      "url": "https://srv…/index.m3u8",
      "proxy_url": "/stream/proxy?url=https%3A%2F%2Fsrv…%2Findex.m3u8",
      "quality": "1080p",
      "type": "hls",
      "headers": {"Referer": "https://www.lookmovie2.to/", "User-Agent": "…"}
    }
  ]
}
```

## Torrent, Skonflix, s.to, WatchLuna, Koddo and StreamXTV

Pick the source in the top bar of the page. The choice is saved in the
browser. When the choice is not Auto, the page resolves only the chosen source
first, with an 8-second timeout so a stalled source does not hang playback.
If that resolve returns no playable streams, fails or times out, the page runs
one parallel resolve of the rest of the live language ladder. The chosen
source's streams are the first fallback: the rest of the ladder is resolved
once more only after all of its streams fail to play. A source that returns no
streams stays dropped for the current play attempt, including its fallback.
For series this key is the TMDB ID plus season and episode; for movies it is
the TMDB ID. The next play starts a new session and tries the sources again.
This memory is kept in the page only and is never saved. Plain peer-to-peer torrents
always sort last, even for a preferred torrent source, so a cached debrid link
plays before a slow magnet. Auto uses the language order with the same sort.
The page passes `lang=en|de` from the EN / GER toggle to all resolvers.
The resolvers use it for their TMDB lookups (`en-US` / `de-DE`) and for
the s.to audio choice. Cache entries are per language.
LookMovie lists English titles, so in German mode the resolver asks
TMDB for the English title (`en-US`) and uses it for the LookMovie search.

- **Torrent** (`torrentio.strem.fun`) — the resolver maps the TMDB ID to an
  IMDb ID (TMDB `external_ids`), requests the Torrentio stream list for the
  movie or `series/{imdb}:{season}:{episode}` and ranks the releases itself:
  first the wanted language (`lang=de` prefers German audio or multi-audio,
  `lang=en` prefers English or untagged releases; foreign-only flags go last),
  then the quality tier (1080p, 720p, 4K, 480p, SD), then web-playable files
  (MP4/H.264, more seeders, sensible size, fewer HEVC/HDR/remux files). CAM, TS,
  screener and zero-seeder torrents are dropped.
  **Debrid (recommended for reliable playback):** set
  `TORRENTIO_DEBRID=realdebrid=KEY` (or another provider, for example
  `alldebrid=KEY`, `premiumize=KEY`, `torbox=KEY`, `debridlink=KEY`) to get
  cached torrents as direct HTTP links (`type: "mp4"` or `"hls"`) through the
  Torrentio resolve URL. The resolver adds `debridoptions=nodownloadlinks`, so
  uncached download links are left out, and a bad key returns a clear error.
  Cached links play through the normal stream proxy and win equal-quality ties.
  **Without a debrid key:** up to `TORRENT_MAX_RESULTS` (default 8) magnets are
  returned as `playable_urls` with `type: "torrent"`, `quality`, `language`,
  `seeders`, `size`, `filename`, `info_hash` and `file_idx`; the magnet carries
  the indexer trackers plus public WebTorrent WSS trackers. The page plays a
  magnet with WebTorrent over WebRTC (bundled at `public/webtorrent.min.js`; the
  root service worker in `public/sw.js` serves the chunks to the video
  element). Public WebTorrent swarms rarely have fast WebRTC peers, so a plain
  magnet is tried only after every direct stream failed. The page starts
  loading the best direct stream in the background while a magnet connects; a
  magnet gets 5 seconds if a direct fallback exists, otherwise 10 seconds. Tune
  with `TORRENTIO_BASE`, `TORRENT_BUDGET_SECONDS` (default 12) and
  `TORRENT_MAX_RESULTS`.
- **Skonflix** (`watch.skonflix.com`) — the resolver asks the watch player for
the stream by TMDB ID. Its first working source is Punkflix
(`/movie/{id}.json`, `/tv/{id}/{season}/{episode}.json`), which returns an HLS
link and VTT subtitles. Flikhub and Vidgold are fallbacks when Punkflix fails.
- **s.to** — `s.to` fails in DNS, so the resolver uses `https://serienstream.to`.
  It finds the series page (direct slug guess plus suggest API and site search),
  opens `/serie/{slug}/staffel-{season}/episode-{episode}`, takes the VOE
  `[data-play-url]` links (Doodstream is Cloudflare-protected and skipped),
  follows `/r?t=…` to the VOE embed (when `/r` answers with its iframe bridge,
  the resolver posts the page's player-prepare form with the CSRF token and `t`
  and reads the host URL from the answer), decodes its player data and returns
  the HLS   link. `lang=de` prefers the German audio label, `lang=en` prefers English,
  and any VOE link is the fallback. s.to has series only: `/resolve/sto`
  returns HTTP 400 for other types, and the page switches to Series when s.to
  is picked. In English mode the resolver asks TMDB for the German series
  title (`de-DE`) to match the s.to page; in German mode it uses the German
  title directly.

- **WatchLuna** (default `lang=en`) and **Koddo** (default `lang=de`) — both sites share one Cine
  catalog, title IDs and Glendale player. `watchluna.com` answers server requests
  with a Cloudflare challenge, so the resolver uses the shared API at
  `https://koddo.to` for both sites. It searches `/v1/search/{title}?lang=en|de`,
  loads the movie or series detail, decodes `embed_ref` to check the TMDB ID,
  checks `/api/player-gate/status` (with saved gate cookies), solves the PoW
  player gate at `/api/player-gate/wait` when needed, warms the stream list on
  the grant's edge host (`/c/v2/{grant}/warm`) and returns direct HLS links
  (Magnum first, then the highest quality) or MP4 links. It accepts movies and
  series, follows `lang=en|de`, and uses `season` and `episode` for series. The stream proxy sends the
  Koddo `Origin` and `Referer` headers to the edge host.   `play_page` uses the
  WatchLuna or Koddo site URL.
- **StreamXTV** (`streamxtv.cloud`, English) — the resolver loads the title
  details from `api.streamxtv.pro/api` (and the season episode names for
  series), then asks the site's default ad-free player service
  (`api.framextv.pro/api/stream`, FrameX TV) for the stream, trying the next
  available provider when one fails. It returns the HLS playlist through the
  FrameX proxy and the subtitle tracks. The stream proxy sends the FrameX
  `Origin` and `Referer` headers. If TMDB cannot find a title, the resolver
  falls back to StreamXTV's own search API. StreamXTV is an English source
  with movies and series.

Base URLs can be changed with `TORRENTIO_BASE` (default
`https://torrentio.strem.fun`), `STO_BASE`, `SKONFLIX_BASE`, `PUNKFLIX_BASE`,
`FLIKHUB_BASE`, `VIDGOLD_BASE`, `KODDO_BASE` (default `https://koddo.to`,
shared Cine API) and `WATCHLUNA_BASE` (default `https://watchluna.com`, used
for WatchLuna page links). StreamXTV uses `STREAMXTV_BASE` (default
`https://streamxtv.cloud`), `STREAMXTV_API` (default
`https://api.streamxtv.pro/api`), `FRAMEXTV_API` (default
`https://api.framextv.pro`), `FRAMEXTV_ORIGIN` (default
`https://framextv.pro`) and `STREAMXTV_BUDGET_SECONDS` (total time budget for
one StreamXTV resolve, default 24 seconds).

## Language toggle

The EN / GER switch in the top bar changes the page language, the TMDB content
language (`en-US` / `de-DE`), the s.to audio preference and the WatchLuna /
Koddo content language. StreamXTV is an English source; the switch still sets
the page and TMDB language. The page builds
every TMDB request through one helper that adds `language` from the switch and
`lang` for the backend proxy (`api_key` when the page calls TMDB directly from
disk). `/api/tmdb/<path>?lang=en|de` also applies it on the server, and the
resolver routes take `lang=en|de` for their TMDB lookups.

## Stream proxy

The resolver reads the stream for the browser. The page loads `/stream/proxy`,
not the CDN. The proxy sends a browser `User-Agent`, `Origin` and `Referer`,
rewrites the playlist, and passes the video parts with byte ranges. The browser
only talks to your machine.

The proxy only fetches hosts that a `/resolve/...` answer gave it. It
refuses IP addresses and bare host names, so it cannot reach your local network.
It also sends video parts as they arrive, so a big file never sits in memory.
Subtitle files use the same proxy (`subtitles[].proxy_url`), so captions also
work when the caption host is blocked. The page shows a Subtitles menu in the
player for every movie and episode that has tracks.

## What it does

1. Search LookMovie with `GET lmscript.xyz/v2/movies/search` (title, year,
   slug, IMDb ID).
2. Ask TMDB for the runtime and IMDb ID of the film (from `tmdb_id`, or a
   TMDB title search when you give no ID).
3. Order the results. A LookMovie slug starts with the IMDb ID, so that result
   goes first.
4. Open `lmscript.xyz/v2/movies/view?slug=…&expand=streams,subtitles` for the
   chosen result. Skip it when its title or year does not fit.
5. Skip it when its duration is far from the TMDB runtime (more than 15% or
   15 minutes off). This catches a page that claims the right film but plays
   another one.
6. Return the HLS stream links of the first result that passes, and its
   subtitles. Try up to three results.
7. For a series (`type=tv`), search `lmscript.xyz/v2/shows/search`, open
   `lmscript.xyz/v2/shows/view?slug=…&expand=episodes`, pick the requested
   season and episode, then read its streams from
   `lmscript.xyz/v2/episodes/view?id=…&expand=streams,subtitles`. TMDB supplies
   the series name, first air year and IMDb ID.
8. Cache the result for 5 minutes (`CACHE_TTL_SECONDS`).

LookMovie API calls retry HTTP 408, 425, 429, 500, 502, 503 and 504 answers and
network errors with a short backoff. Defaults: 6 attempts, 6 seconds per try,
0.3 second base delay, and a 20 second budget for one resolve. Change them with
`LOOKMOVIE_RETRY_ATTEMPTS`, `LOOKMOVIE_RETRY_TIMEOUT`, `LOOKMOVIE_RETRY_DELAY`,
and `LOOKMOVIE_BUDGET_SECONDS`.

Stream links are short-lived and tied to the IP that resolved them. If one
expires, press Play again.

## If playback fails

- **LookMovie blocked the proxy exit IP (HTTP 403).** LookMovie does not allow
  the proxy exit IP. Use a proxy with an allowed residential IP, or remove
  `LOOKMOVIE_PROXY` and use a home or office network.
- **LookMovie blocked this network (HTTP 403).** Your network is blocked. Try a
  phone hotspot or another internet connection, or set `LOOKMOVIE_PROXY`.
- **LookMovie is having a service outage (HTTP 500/502/503/504).** LookMovie's
  own API is down or overloaded. The message also shows the service update from
  LookMovie's site. The resolver already retries for up to 20 seconds. Wait a
  little and press Play again.
- **No close match.** LookMovie does not have that title. Try another movie.
- **LookMovie has no real film for "…".** The title, the year or the video
  length does not fit any result. The message says what LookMovie has instead.
- **The page shows no movies.** Check `TMDB_API_KEY` in `.env`, then restart.
- **The resolver does not know this stream link.** The link went stale, or the
  resolver restarted. Press Play again.
- **Port 8000 is busy.** Change the port in `docker-compose.yml` and open the
  new one.

## Use a resolver on another machine

Add `?resolver=http://<host>:8000` to the page URL. The browser must be able to
reach that host. Do not use an `http` resolver from the `https` deployed page:
the browser blocks that mix.

## Legal

LookMovie is an unlicensed streaming site. Stream links may be short-lived,
region-blocked or removed. Verify legality in your jurisdiction before use.
