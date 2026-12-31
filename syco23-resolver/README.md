# SYCO23 — LookMovie Stream Resolver

FastAPI app that turns a movie title or a series episode (season and episode
number, or a TMDB ID) into a real LookMovie HLS stream URL. It also serves the
frontend, so the page and the stream calls share one origin.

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
5. Search for a title or pick a genre chip to browse. Pick a movie and press
   **Play stream**. Or pick a series, choose a season and an episode, and press
   **Play stream**.

The page comes from `../public` and is mounted read-only into the container, so
page edits show up after a reload.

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
- `GET /api/tmdb/<path>` — TMDB proxy (keeps the API key on this machine)
- `GET /resolve/lookmovie?title=Fight%20Club&year=1999&tmdb_id=550` — resolve movie streams
- `GET /resolve/lookmovie?title=Breaking%20Bad&year=2008&type=tv&season=1&episode=1` — resolve a series episode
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

## Stream proxy

The resolver reads the stream for the browser. The page loads `/stream/proxy`,
not the CDN. The proxy sends a browser `User-Agent`, `Origin` and `Referer`,
rewrites the playlist, and passes the video parts with byte ranges. The browser
only talks to your machine.

The proxy only fetches hosts that a `/resolve/lookmovie` answer gave it. It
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
