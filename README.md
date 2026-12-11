# syco23-lookmovie-resolver
SYCO23 random movie stream frontend and LookMovie HLS resolver backend

## Two parts

- `public/index.html` — the movie page. Vercel serves it and the `/api` function.
- `syco23-resolver/` — the FastAPI resolver that finds real LookMovie streams.

## Playback

LookMovie blocks Vercel, so the deployed page can show posters but cannot play.
To watch, run the resolver on your own network. It serves the same page at
<http://localhost:8000>, where playback works.

```bash
cd syco23-resolver
cp .env.example .env      # then put your TMDB key in .env
docker compose up --build
```

See `syco23-resolver/README.md` for the steps without Docker.
