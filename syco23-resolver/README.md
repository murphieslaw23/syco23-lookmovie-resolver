# SYCO23 — LookMovie Stream Resolver

FastAPI app that turns a movie title (or TMDB ID) into a real LookMovie HLS
stream URL. It also serves the frontend, so the page and the stream calls share
one origin.

## Why run it at home

LookMovie answers normal home and office networks. It blocks most server
networks, including Vercel. That is why the deployed page can show posters but
cannot play. Run this app on your own computer and open the page from it.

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
5. Pick a movie and press **Play stream**.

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

- `GET /` — the movie page
- `GET /health` — health check
- `GET /api/tmdb/<path>` — TMDB proxy (keeps the API key on this machine)
- `GET /resolve/lookmovie?title=Fight%20Club&year=1999&tmdb_id=550` — resolve streams
- `GET /stream/proxy?url=<cdn url>&ref=<play page>` — stream proxy (see below)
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
      "quality": "480p",
      "type": "hls",
      "headers": {"Referer": "https://www.lookmovie2.to/movies/play/…"}
    }
  ]
}
```

## Stream proxy

The resolver reads the stream for the browser. The page loads `/stream/proxy`,
not the CDN. The proxy sends a browser `User-Agent`, rewrites the playlist, and
passes the video parts with byte ranges. The browser only talks to your machine.
This also works when your network blocks the CDN.

You can leave the `Referer` header off: the CDN answers without it (checked).

The proxy only fetches hosts that a `/resolve/lookmovie` answer gave it. It
refuses IP addresses and bare host names, so it cannot reach your local network.
It also sends video parts as they arrive, so a big file never sits in memory.

## What it does

1. Search LookMovie with `/api/v1/movies/do-search/`.
2. Ask TMDB for the runtime and IMDb ID of the film (from `tmdb_id`, or a
   TMDB title search when you give no ID).
3. Order the results. A LookMovie slug starts with the IMDb ID, so that result
   goes first.
4. Open `/movies/play/<slug>` and read the title, the year and the stream token
   from the page. Skip the page when its title or year does not fit.
5. Read the video length from the playlist. Skip it when it is far from the TMDB
   runtime (more than 15% or 15 minutes off). This catches a page that claims
   the right film but plays another one.
6. Try up to three results. Ask `/api/v1/security/movie-access` for the stream
   URLs of the first page that passes.
7. Cache the result for 5 minutes (`CACHE_TTL_SECONDS`).

Stream links are short-lived. If one expires, press Play again.

## If playback fails

- **LookMovie blocked this network (HTTP 403).** Your network is blocked. Try a
  phone hotspot or another internet connection.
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
