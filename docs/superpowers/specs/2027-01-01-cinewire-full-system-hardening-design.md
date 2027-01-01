# CINEWIRE Full-System Hardening — Design

**Date:** 2027-01-01  
**Baseline:** `main` at `cfea015b2a04ed890a1ce9637654d89c1306d2ee`  
**Scope:** Frontend runtime, responsive UX behavior, backend stream proxy, frontend/backend reliability and verification.

## Goal

Reduce avoidable startup cost and playback failure, prevent unsafe proxy redirect traversal, close insecure signing defaults, and correct session-statistics and featured-control state without changing the product architecture or source-provider behavior.

## Audit findings

### Critical — redirect checks run after redirects

`api/_backend_shared.py::_proxy_stream` constructs HTTPX clients with automatic redirect following. It checks the final URL only after `client.send(...)` has followed redirects. Both the Vercel and local proxy routes request `reject_private_redirect=True`, but that flag cannot prevent the already-followed hop. The common helper must process each redirect manually, validate scheme and host before the next request, close intermediate responses, and enforce a small redirect cap.

The host policy rejects IP literals and local suffixes, but does not resolve public-looking DNS names to verify their address. This change closes direct/private redirect hops and documents the DNS-rebinding limitation; it is not represented as a complete DNS-pinning solution.

### High — insecure default proxy signing secret

`api/index.py` falls back to the public constant `syco23-lookmovie-proxy` if neither `PROXY_SECRET` nor `TMDB_API_KEY` exists. Proxy signing must fail closed instead. Operators must provide a stable `PROXY_SECRET` or TMDB key; empty configuration must not produce forgeable signed links.

### High — blocking, floating HLS dependency

The page synchronously loads `hls.js@latest` before application scripts, even when the visitor only browses or uses a native-HLS browser. This creates a blocking third-party startup dependency and permits an unreviewed upstream version change. Load a pinned HLS.js release asynchronously only when a non-native HLS stream actually requires it. Keep MP4, native HLS and WebTorrent flows independent. Do not mark an HLS fallback candidate dead merely because the library has not yet been loaded.

### Medium — featured controls and session metrics

The featured Watchlist button and label are not refreshed as part of the language-switch routine. Resetting the featured title also updates the label before resetting the media type. Synchronize both during locale changes and resets.

Browser-session elapsed time is calculated only when the Watchlist is rendered, so it remains stale while the user stays on that view. Update that single metric while the Watchlist is visible, and clear the ticker when leaving the view. Stream statistics currently increment for every candidate attachment, including fallback attachments; count one playback attempt per `playStream()` invocation and label the metric accurately as attempts.

## Chosen approach

1. Keep the existing FastAPI/Vercel and local FastAPI backends. Add a shared, testable redirect-by-redirect transport helper in `api/_backend_shared.py`.
2. Make Vercel proxy signing fail closed and document `PROXY_SECRET`.
3. Extract a tiny dependency-script loader into `public/assets/dependency-loader.js`, pin HLS.js to the verified release `1.7.5`, and defer loading until required. Test concurrent loads, successful load, and retry after failure with Node's built-in test runner.
4. Correct featured label synchronization and keep Watchlist duration live only while that view is open.
5. Add backend unit tests and a GitHub Actions quality workflow for the existing Node suite, backend security tests, and Python compilation.
6. Review desktop/mobile CSS statically and retain the current responsive layouts and accessibility semantics.

## Alternatives considered

- **Large frontend rewrite/framework migration:** rejected. It multiplies regression risk and does not address the concrete defects more directly than the current vanilla-JS architecture.
- **Only adjust UI and leave proxy transport unchanged:** rejected. The redirect-order issue is a security boundary and needs to be corrected in shared backend code.
- **Keep loading unpinned HLS.js at startup:** rejected because it adds work to every page load and makes playback depend on a moving external target.

## Non-goals

- No changes to resolver source selection, resolver scraping logic, title ranking, TMDB query semantics, or media catalogs.
- No changes to access-token policy or permissive CORS configuration, because the local cross-origin resolver deployment mode needs separate product/security decisions.
- No framework migration, DB introduction, server-side Watchlist, or persistent cross-device session analytics.
- No claim of browser-rendered, screen-reader, or real-device QA where the connected browser is unavailable.

## Risks and mitigations

- Redirect validation can reject unusual but public redirect chains. Mitigate with a small explicit redirect limit and tests for relative redirects.
- HLS.js loading becomes asynchronous. Keep it outside MP4 and native HLS flows, use a shared promise, and guard against stale playback sessions before attaching.
- External library hosting remains a dependency. Pin the version, load it only on demand, and retain the native HLS path.
- DNS rebinding is not completely prevented by hostname validation alone. Call this out as a residual risk rather than overstating protection.

## Acceptance criteria

- A redirect to a disallowed host is rejected before that destination is requested.
- Relative redirects between allowed hosts work; loops/excessive chains fail safely; intermediate response/client resources are closed.
- Missing signing secrets cannot generate valid proxy signatures.
- The initial app HTML no longer blocks on a floating HLS.js script.
- HLS.js is loaded once, asynchronously, only when needed; MP4/native HLS and torrent playback do not await it.
- Featured Watchlist labels update after EN/DE switching and media-type reset.
- Watchlist session duration updates while visible and its timer stops outside the Watchlist.
- Fallback attachments do not inflate the playback-attempt metric.
- Existing Node tests plus new backend/frontend utility tests pass in CI.
- Responsive styling remains unchanged except any narrowly justified fixes found by source checks.
