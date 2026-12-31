# CINEWIRE
CINEWIRE movie and series discovery and streaming frontend and LookMovie HLS resolver backend

## Two parts

- `public/index.html` — the movie and series page (Movies/Series switch, search
  box, genre filters, season and episode pickers, subtitle menu). Vercel serves
  it and the `/api` function.
- `api/index.py` — the Vercel function. It resolves LookMovie streams through the
  current LookMovie API (`lmscript.xyz`) and proxies the stream with signed
  links. Routes: `/api/health`, `/api/tmdb/<path>`, `/api/resolve/lookmovie`,
  `/api/stream/proxy` (also at `/stream/proxy`).
  `/api/resolve/lookmovie?tmdb_id=1396&title=Breaking+Bad&year=2008&type=tv&season=1&episode=1`
  resolves a series episode; `type=movie` (the default) resolves a movie.
- `syco23-resolver/` — the same resolver as a local FastAPI app (Docker).

## Playback

LookMovie sometimes blocks server networks, including Vercel's (HTTP 403), and
its stream CDN only accepts links from the IP that resolved them. When the
deployed backend gets HTTP 403:

- Set `LOOKMOVIE_PROXY=http://user:pass@host:port` in the Vercel project
  (Settings → Environment Variables) to a proxy with a stable exit IP, then
  redeploy. One proxy is used for the API and for the stream, so the IP stays
  the same. `socks5://` works too (adds `socksio`). If LookMovie blocks the
  proxy exit IP, use a proxy with an allowed residential IP.
- Or run the resolver on your own network, where LookMovie answers directly:

```bash
cd syco23-resolver
cp .env.example .env      # then put your TMDB key in .env
docker compose up --build
```

Then open <http://localhost:8000>; the page and the resolver share one origin.

See `syco23-resolver/README.md` for the steps without Docker.

## Retries

LookMovie sometimes answers HTTP 500 or 502 for a short time under load. The
resolver retries those server errors and network errors with a short backoff
(6 tries and a 20 second total budget for one resolve). If every try fails, the
page shows `LookMovie is having a service outage (HTTP 502).` and the service
update from LookMovie's site. Retries use the same proxy as the first request.

You can change these settings in the environment:
`LOOKMOVIE_RETRY_ATTEMPTS` (default 6), `LOOKMOVIE_RETRY_TIMEOUT` (seconds per
try, default 6), `LOOKMOVIE_RETRY_DELAY` (base delay in seconds, default 0.3),
and `LOOKMOVIE_BUDGET_SECONDS` (total time for LookMovie API calls in one
resolve, default 20).

## Browse and search

The page loads popular movies and series from TMDB by default. Use the search
box to find a title by name, or pick a genre chip to list popular titles in that
genre. Search and genre results come from TMDB (20 titles per page), and **Load
more** fetches the next page. Playback still resolves the chosen title through
LookMovie. Switching between Movies and Series clears the search and genre
filter for the new mode.

## Watchlist

Save movies and series with the bookmark control on each poster. The Watchlist
header control opens the saved collection; the Movies/Series switch filters it
by media type. Saved entries persist in the current browser using the
`cinewire:watchlist` local-storage key. No account or server-side sync is
required, and the collection is local to that browser/device. Removing a saved
title updates the collection immediately.

## Access token

Set `ACCESS_TOKEN` in the Vercel project (Production) and redeploy to require a
shared token on the live resolver and stream proxy. `/api/health` then shows
`"auth": true`, and the page asks for the token once and saves it in the browser.
Without the token, `/api/resolve/lookmovie` and `/stream/proxy` return HTTP 401,
so strangers cannot spend the LookMovie proxy bandwidth. API clients can send the
token as `?token=...` or as an `X-Access-Token` header. When `ACCESS_TOKEN` is
not set (the local resolver default), the resolver stays open.

## Deployment

- The Vercel project currently linked to this GitHub
  repository. A push to `main` deploys `public/index.html` and the FastAPI
  function `api/index.py` (routes under `/api`, plus `/resolve/lookmovie` and
  `/stream/proxy` rewrites).
- Set `LOOKMOVIE_PROXY` in the Vercel project (Settings → Environment Variables,
  Production) and redeploy. `/api/health` shows `"proxy": true` when it is set.
- One proxy is used for the LookMovie API and for the stream CDN. The exit IP
  must stay the same for a whole playback.
