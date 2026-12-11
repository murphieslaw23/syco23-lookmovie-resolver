# SYCO23 — LookMovie Stream Resolver

Python backend that resolves LookMovie (lookmovie2.to) HLS stream URLs from a TMDB ID,
designed to sit behind the SYCO23 random-movie-stream frontend.

## Endpoints

- `GET /health` — health check
- `GET /resolve/lookmovie?tmdb_id=550&type=movie` — resolve playable HLS streams

## Response

```json
{
  "status": "success",
  "tmdb_id": "550",
  "playable_urls": [
    {
      "url": "https://cdn.example.com/stream.m3u8",
      "quality": "1080p",
      "type": "hls",
      "headers": {"Referer": "https://lookmovie2.to", "User-Agent": "..."},
      "server": "LookMovie"
    }
  ]
}
```

## Run

```bash
cp .env.example .env
# edit .env with your TMDB_API_KEY
docker compose up --build
```

The frontend expects this backend at the `resolveLookMovieStream()` endpoint. Update the
`resolverUrl` in `syco23-random-movie-stream.html` to point at your deployed instance.

## Legal

LookMovie is an unlicensed streaming site. Stream URLs may be short-lived, region-blocked,
or require specific headers. Verify legality in your jurisdiction before use.
