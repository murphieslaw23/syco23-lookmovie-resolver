# CINEWIRE
CINEWIRE movie and series discovery and streaming frontend with Torrent, LookMovie, Skonflix, s.to, WatchLuna, Koddo and StreamXTV stream resolvers

## Structure

- `public/index.html` — the CINEWIRE movie and series page (source switch LookMovie /
  Skonflix / s.to / WatchLuna / Koddo / StreamXTV, icon header with Explore and
  search toggles, EN / DE language toggle and settings, Movies/Series switch,
  Explore hub and collection views, season and episode pickers, subtitle menu).
  Vercel serves it and the `/api` function.
- `public/assets/rail-controller.js` — the shared rail controller. It renders
  teasers, appends cards, updates the discovery headings and visibility, and
  handles Show more state for every discovery rail and the recommendation rail.
  The page passes its helpers in; Node can load it directly with `require()`.
- `public/assets/rail-loaders.js` — the discovery and recommendation rail data
  loaders. They fetch the TMDB lists and personal recommendations, then pass
  the results to the rail controller. Node can also load this file directly
  with `require()`.
- `public/assets/explore-hub.js` — the Explore hub data loader. It loads genre,
  studio / network, actor and topic cards from TMDB, adds images, counts, top
  titles or popularity details, and caches the result per mode and language.
  Node can also load this file directly with `require()`. Run all frontend unit
  tests with
  `node --test tests/explore-hub.test.js tests/rail-controller.test.js tests/rail-loaders.test.js`.
- `api/_resolvers.py` — the shared resolver code. It resolves streams through
  Torrent (Torrentio over web, ranked by language, quality and web-playable
  speed), LookMovie (`lmscript.xyz`), Skonflix (its watch player → Punkflix HLS),
  s.to (`serienstream.to` → VOE), WatchLuna / Koddo (shared Cine catalog and
  Glendale player), and StreamXTV (its catalog API and FrameX TV players).
- `api/_backend_shared.py` — the shared backend helpers. It holds the source
  table (query defaults and validation rules), the resolve query dependency,
  access-token check, resolver dispatch, stream proxy transport, TMDB query
  helper, health payload and answer shaping. Both backends import both shared
  files; each keeps its own cache and proxy authorization.
- `api/index.py` — the Vercel function. It serves these routes, caches TMDB
  answers in memory (`TMDB_CACHE_TTL_SECONDS`, default 600), proxies the
  stream with signed links, and adds `proxy_url` fields to the resolver answers.
  Routes:
  `/api/health`, `/api/tmdb/<path>`, `/api/resolve/lookmovie`,
  `/api/resolve/skonflix`, `/api/resolve/sto`, `/api/resolve/watchluna`,
  `/api/resolve/koddo`, `/api/resolve/streamxtv`, `/api/resolve/torrent`,
  `/api/stream/proxy` (also at `/stream/proxy`).
  `/api/resolve/lookmovie?tmdb_id=1396&title=Breaking+Bad&year=2008&type=tv&season=1&episode=1`
  resolves a series episode; `type=movie` (the default) resolves a movie.
- `syco23-resolver/` — the local FastAPI app (Docker). It imports both shared
  modules and keeps its own routes, cache, stream allowlist and proxy link
  builder.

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

## Browse, Explore and search

The page loads popular movies and series from TMDB by default. Click the search
icon to open the search bar and find a title by name. The search bar closes with
Escape, a click outside or a search submit.

The compass button in the header, or **Explore** in the mobile navigation, opens
the Explore view. It replaces the old genre dropdown with four horizontal
carousels:

- **Genres** — every TMDB genre with a backdrop, title count and top title.
- **Studios & networks** — curated production companies (movies) or networks
  (series) with a backdrop, title count and top title.
- **Actors & creators** — popular people with a profile image, popularity score
  and known-for titles.
- **Topics** — curated discovery collections such as Hidden gems, Critically
  acclaimed, New & popular, Timeless classics, Sci-fi worlds, Binge-worthy and
  Crime & mystery, with a backdrop, title count and description.

Use the arrow buttons or swipe a carousel to scroll. Clicking a card opens a
collection grid with a **Back to Explore** button. Genre, studio and topic
collections come from TMDB Discover (20 titles per page, **Load more** fetches
the next page). Actor collections list that person's movies or series for the
active mode, sorted by popularity. Search and collection results come from TMDB
(20 titles per page for search), and **Load more** fetches the next page.
Playback still resolves the chosen title through the active source. The search,
watchlist, Explore and collection views hide the featured hero and the discovery
rails; clicking a result or watchlist card opens it as the selected title for
details and playback. Switching between Movies and Series keeps the Explore
view open with the new mode's carousels. Switching language reloads Explore and
collection data in the new language. The Explore data is cached in the page per
mode and language. A lane with a failed load, or a card with a missing image or
count, is not cached, so the next visit retries it.

## Sources

Pick the source in the top bar of the page, or in **Settings** on smaller
screens. The choice is saved in the browser. When the choice is not Auto, the
page resolves only the chosen source first, with an 8-second timeout so a
stalled source does not hang playback. If that resolve returns no playable
streams, fails or times out, the page runs one parallel resolve of the rest of
the live language ladder. The chosen source's streams are the first fallback:
the rest of the ladder is resolved once more only after all of its streams fail
to play. A source that returns no streams stays dropped for the current play
attempt, including its fallback. For series this key is the TMDB ID plus season
and episode; for movies it is the TMDB ID. The next play starts a new session
and tries the sources again. This memory is kept in the page only and is never
saved. Plain peer-to-peer torrents always sort last, even for a
preferred torrent source, so a cached debrid link plays before a slow magnet.
Auto uses the language order with the same sort.

- **LookMovie** (default) — `GET /resolve/lookmovie?tmdb_id=…&title=…&year=…&type=movie|tv&season=…&episode=…&lang=en|de`.
  See the sections above and `syco23-resolver/README.md`. In German mode the
  page sends German titles; the resolver asks TMDB for the English title
  (`en-US`) and searches LookMovie with it.
- **Skonflix** — `GET /resolve/skonflix?tmdb_id=…&type=movie|tv&season=…&episode=…&lang=en|de`.
  The resolver asks the Skonflix watch player (`watch.skonflix.com`) for the
  stream by TMDB ID. The player's first working source is Punkflix
  (`punkflix.net/movie/{id}.json`, `/tv/{id}/{season}/{episode}.json`), which
  returns an HLS link and subtitle tracks. Flikhub and Vidgold are fallbacks.
  A `title` also works when there is no TMDB ID: the resolver looks the title up on TMDB to get the ID (this needs a working TMDB key).
- **s.to** — `GET /resolve/sto?title=…&year=…&season=…&episode=…&lang=de|en`.
  `s.to` does not resolve in DNS, so the resolver uses its mirror
  `https://serienstream.to`. It finds the series page, opens
  `/serie/{slug}/staffel-{season}/episode-{episode}`, picks a `[data-play-url]`
  link (VOE only, because Doodstream is Cloudflare-protected), follows the
  redirect to the VOE embed (when `/r` answers with its iframe bridge, the
  resolver posts the page's player-prepare form and reads the host URL from
  the answer), decodes the player data and returns the HLS link.
  s.to is a German site. `lang=en` prefers the English audio label, `lang=de`
  (default) prefers German; if the preferred label is missing, any VOE link is
  used. s.to has series only: `/resolve/sto` returns HTTP 400 for other types,
  and the page switches to Series when s.to is picked. In English mode the page
  sends the English TMDB title, so the resolver asks TMDB for the German title
  (`de-DE`) to find the s.to page; in German mode it uses the German title
  directly.

- **WatchLuna** (default `lang=en`) and **Koddo** (default `lang=de`) —
  `GET /resolve/watchluna?tmdb_id=…&title=…&year=…&type=movie|tv&season=…&episode=…&lang=en|de`
  and the same for `/resolve/koddo` (default `lang=de`). Both sites share one
  Cine catalog, title IDs and Glendale player. `watchluna.com` answers server
  requests with a Cloudflare challenge, so the resolver uses the shared API at
  `https://koddo.to` for both. It finds the title ID by search, checks the
  decoded `embed_ref` against the TMDB ID, checks the player-gate status and
  keeps gate cookies, solves the player-gate proof of work when needed, warms
  the stream list on the grant's edge host, and returns direct HLS (prefer
  Magnum, then the highest quality) or MP4 links. The page opens WatchLuna movie
  and series pages under   `https://watchluna.com` and Koddo pages under `https://koddo.to`. Both sources
  accept movies and series and follow the page's EN / GER toggle (`lang=en|de`). The stream proxy
  sends the Koddo `Origin` and `Referer` for the edge host.
- **Torrent** — `GET /resolve/torrent?tmdb_id=…&title=…&year=…&type=movie|tv&season=…&episode=…&lang=en|de`.
  The resolver maps the TMDB ID to an IMDb ID (TMDB `external_ids`), asks
  Torrentio (`torrentio.strem.fun`) for the torrent list of the movie or episode,
  and ranks every release by itself: first the language (`lang=de` prefers
  German audio or multi-audio; `lang=en` prefers English or untagged releases,
  foreign-only flags go last), then the quality tier (1080p, 720p, 4K, 480p,
  SD), then web-playable files (MP4/H.264, more seeders, sensible size, fewer
  HEVC/HDR/remux files). CAM, TS and screener releases and torrents with no
  seeders are dropped.
  **Debrid (recommended for reliable playback):** set
  `TORRENTIO_DEBRID=realdebrid=KEY` (or another provider, for example
  `alldebrid=KEY`, `premiumize=KEY`, `torbox=KEY`, `debridlink=KEY`,
  `offcloud=KEY`, `putio=KEY`, `easydebrid=KEY`) with your provider API key.
  Torrentio then returns cached torrents as direct HTTP links (`type: "mp4"` or
  `"hls"`) through its resolve URL; the resolver adds
  `debridoptions=nodownloadlinks` so uncached download links are left out, and
  a bad key returns a clear error. These cached links are picked before a
  direct stream of the same quality and before any stream of lower quality,
  and play through the normal stream proxy.
  **Without a debrid key:** the answer holds up to `TORRENT_MAX_RESULTS`
  magnets (`type: "torrent"`, plus `quality`, `language`, `seeders`, `size`,
  `filename`, `info_hash`, `file_idx`) with public WebTorrent WSS trackers. The
  page plays a magnet with WebTorrent over WebRTC (the bundled script
  `public/webtorrent.min.js`; the service worker in `public/sw.js` serves the
  file chunks to the video element). Public WebTorrent swarms rarely have fast
  WebRTC peers, so a plain magnet is tried only after every direct stream
  failed. The page starts loading the best direct stream in the background
  while a magnet connects; a magnet gets 5 seconds if a direct fallback exists,
  otherwise 10 seconds. Base and limits: `TORRENTIO_BASE` (default
  `https://torrentio.strem.fun`), `TORRENT_BUDGET_SECONDS` (default 12) and
  `TORRENT_MAX_RESULTS` (default 8).
- **StreamXTV** (English) — `GET /resolve/streamxtv?tmdb_id=…&title=…&year=…&type=movie|tv&season=…&episode=…&lang=en`.
  `streamxtv.cloud` lists movies and series with TMDB IDs through
  `api.streamxtv.pro/api`. The resolver loads the title details (and the season
  episode names), then asks the site's default ad-free player service
  (`api.framextv.pro/api/stream`, FrameX TV) for the stream. When a provider
  fails, it tries the next available provider. It returns the HLS playlist
  through the FrameX proxy and the subtitle tracks. StreamXTV is an English
  source with movies and series. If TMDB cannot find a title, the resolver
  falls back to StreamXTV's own search API. The stream proxy sends the FrameX
  `Origin` and `Referer` headers.

The base URLs can be changed in the environment: `STO_BASE`
(default `https://serienstream.to`), `SKONFLIX_BASE`, `PUNKFLIX_BASE`,
`FLIKHUB_BASE`, `VIDGOLD_BASE`, `KODDO_BASE` (default `https://koddo.to`,
shared Cine API) and `WATCHLUNA_BASE` (default `https://watchluna.com`, used
for WatchLuna page links). StreamXTV uses `STREAMXTV_BASE` (default
`https://streamxtv.cloud`), `STREAMXTV_API` (default
`https://api.streamxtv.pro/api`), `FRAMEXTV_API` (default
`https://api.framextv.pro`), `FRAMEXTV_ORIGIN` (default
`https://framextv.pro`) and `STREAMXTV_BUDGET_SECONDS` (total time budget for
one StreamXTV resolve, default 24 seconds).

## Language toggle (EN / DE)

The top bar has one language button. It shows the active language (`EN` or
`DE`) and switches to the other language on click. It changes the page labels
and the TMDB language. Every TMDB request from the page has `language=en-US` or
`language=de-DE`, so titles, overviews, genres, episode names and search
results follow the switch. Requests through the backend proxy also carry
`lang=en|de`; the proxy maps `lang` to the TMDB language and uses it over a
conflicting `language` tag. In direct file mode the browser calls TMDB itself
with the same `language` and the local API key. The resolver uses `lang` for
its own TMDB lookups and keeps one cache entry per language. `lang` is also the
audio language passed to s.to. StreamXTV is an English catalog; its resolver
keeps one cache entry per `lang` but returns its English title and streams.
The choice is saved in the browser. Switching language reloads the current
list in the new language.

## Overview design

The overview shows each TMDB category (Trending, Most popular, Top rated, Now
playing / Currently on air) with six entries at first: one large teaser with
backdrop, rating, year, genres and overview text, plus five posters. **Show
more** loads the next entries (and the next TMDB page when needed). The
**Continue watching** and **Recommended for you** rails use the same layout.
The shared rail logic lives in `public/assets/rail-controller.js` and
`public/assets/rail-loaders.js`.

## Settings

The header gear button opens **Settings** (saved in the browser):

- **Language** — English or German. Same as the EN / GER switch.
- **Resolver** — Automatic picks the best source for the language. Choosing a
  source uses only that source and shows its error if it cannot play.
- **Preferred quality** — Automatic (best available) or 4K, 1080p, 720p, 480p.
- **Maximum quality** — No limit or 4K, 1080p, 720p, 480p. Streams above the
  limit are skipped; if none fit, the lowest available stream is used.
- **Clear watch history** — Deletes the local resume progress and viewing
  history.

Preferences are stored under the local-storage keys `cinewire:resolver`,
`cinewire:quality` and `cinewire:max-quality`.

## Resume watching and recommendations

Playback progress is saved in this browser (`cinewire:resume`). The overview
shows a **Continue watching** rail with progress bars. Clicking a card loads
the title (and the saved season and episode for series) and continues from the
saved position. Pressing **Play stream** also continues from the saved
position. Finished titles leave the rail automatically.

Each started stream is also stored in the local viewing history
(`cinewire:history`). The **Recommended for you** rail asks TMDB for
recommendations of the most recent titles and falls back to the most used
genre. No account or server-side sync is needed; both lists stay local.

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

## Stream proxy signing secret

The Vercel stream proxy signs CDN URLs with HMAC. Set a dedicated, stable
`PROXY_SECRET` in the Vercel project (Production) and redeploy. Generate one
with `openssl rand -hex 32`. When `PROXY_SECRET` is omitted, the deployment
uses `TMDB_API_KEY` as its signing key for compatibility. If neither value is
configured, signed stream proxy URLs fail closed with HTTP 503; no public
fallback secret is used. Keep this value stable across deployments so cached
resolver responses remain valid.

## Deployment

- The Vercel project currently linked to this GitHub
  repository. A push to `main` deploys `public/index.html`, the shared
  `api/_resolvers.py` and `api/_backend_shared.py` modules and the FastAPI
  function `api/index.py` (routes under `/api`, plus   `/resolve/lookmovie`, `/resolve/skonflix`, `/resolve/sto`,
  `/resolve/watchluna`, `/resolve/koddo`, `/resolve/streamxtv`,
  `/resolve/torrent` and `/stream/proxy` rewrites).
- The Docker build uses the repository root as its build context, so the image
  can copy both shared modules next to the local app. `docker-compose.yml` sets
  this automatically. For Fly, run `fly deploy --config syco23-resolver/fly.toml`
  from the repository root.
- Set `LOOKMOVIE_PROXY` in the Vercel project (Settings → Environment Variables,
  Production) and redeploy. `/api/health` shows `"proxy": true` when it is set.
- One proxy is used for the LookMovie API and for the stream CDN. The exit IP
  must stay the same for a whole playback.


## Progressive Web App

CINEWIRE ships as an installable Progressive Web App (PWA):

- `public/manifest.webmanifest` declares the app name, standalone display,
  launch URL, theme colors and app icon.
- `public/assets/cinewire-pwa-icon.svg` is the square install / home-screen
  icon with a dark background and a centered mark.
- `public/sw.js` precaches the app shell, refreshes navigations from the
  network and serves the cached shell when offline.
- TMDB, resolver, token and stream endpoints are deliberately network-only;
  the service worker never stores API or media responses.
- Chromium-based browsers expose an **Install app** action when their install
  criteria are met. On iOS, use Safari's Share menu → **Add to Home Screen**.

The first visit must be online so the app shell can be installed and cached.
Discovery, search, metadata and playback still require a network connection.
