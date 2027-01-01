# CINEWIRE Full-System Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans or superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Harden stream proxy redirects and signing, reduce blocking frontend startup work, and correct state/metrics synchronization.

**Architecture:** Keep the existing FastAPI/Vercel and local FastAPI split with shared proxy logic. Extract only the async script loader for deterministic frontend testing; keep the rest of the existing vanilla-JS page and styling intact.

**Tech Stack:** Python 3.12, FastAPI, HTTPX, httpx.MockTransport, vanilla JavaScript, Node's built-in `node:test`, GitHub Actions.

**Spec:** `docs/superpowers/specs/2027-01-01-cinewire-full-system-hardening-design.md`

## Global Constraints

- Preserve CINEWIRE public identity and do not expose legacy SYCO23 / SYSTEM CORRUPT labels.
- Do not change resolver source ordering, upstream resolver parsing, media selection, TMDB search or playback semantics beyond the specified fixes.
- Keep the implementation dependency-light; do not introduce a frontend framework or package manager.
- Every stream redirect hop must be validated before it is requested.
- Do not use a public constant as a production signing secret.
- HLS.js must be pinned and loaded only when required; MP4, native HLS and torrent paths must remain independent.
- Do not claim rendered-browser QA when the connected Browser context is unavailable.

## Review Focus

- Redirect responses without `Location`, malformed URLs, private/IP-literal hosts, relative URLs, HTTPS/HTTP scheme validation and redirect loops.
- Proxy signing when both `PROXY_SECRET` and `TMDB_API_KEY` are absent.
- Concurrent HLS load requests, failed script load followed by retry, stale playback during dependency loading, and HLS fallback candidate preloading.
- Featured button locale updates and reset state for movies vs series.
- Watchlist duration refresh and timer cleanup while navigating away.
- Playback attempt counting across multiple resolver candidates and stream fallbacks.

---

### Task 1: Secure the shared stream proxy redirect chain

**Files:**
- Modify: `api/_backend_shared.py`
- Create: `tests/test_backend_proxy_security.py`

**Interfaces:**
- Add `async _send_stream_request(client, target, headers, *, reject_private_redirect=True, max_redirects=5)`.
- The helper returns the final non-redirect `httpx.Response` opened with `stream=True`; it raises `HTTPException(502)` when a redirect target is invalid or the redirect cap is exceeded.
- Each hop uses `client.send(..., stream=True, follow_redirects=False)`; validate the next absolute URL before issuing it.

- [x] **Step 1: Add focused tests.** Covers blocked private/IP-literal redirect target, malformed/relative/cross-host redirects, missing Location, trailing-dot localhost and over-limit chains with `httpx.MockTransport`.
- [ ] **Step 2: Run tests and verify the unsafe redirect test fails against the old implementation.**
- [x] **Step 3: Implement the helper.** Closes each intermediate response, preserves the final streaming response, validates scheme/host/port before each request and maps malformed redirect URLs to controlled HTTP 502 errors.
- [x] **Step 4: Route `_proxy_stream` through the helper.** Both local and Vercel backends use the shared redirect-by-hop transport.
- [x] **Step 5: Run all Python security tests.** Nine backend security tests pass.

### Task 2: Fail closed when Vercel signing secret is absent

**Files:**
- Modify: `api/index.py`
- Modify: `README.md`
- Modify: `tests/test_backend_proxy_security.py`

**Interfaces:**
- Proxy signing secret is `PROXY_SECRET` when set, otherwise `TMDB_API_KEY`; otherwise it is empty.
- `_sign` must raise `HTTPException(503)` with a safe operator-facing message when empty.
- `_valid_sig` must reject all signatures when empty.

- [ ] **Step 1: Add failing tests** for the empty-secret signing and validation cases.
- [ ] **Step 2: Run tests and confirm they fail against the hard-coded fallback.**
- [x] **Step 3: Remove the constant fallback and implement fail-closed behavior.**
- [x] **Step 4: Document a generated stable `PROXY_SECRET` in the deployment README.**
- [x] **Step 5: Re-run Python security tests and compile the backend modules.**

### Task 3: Lazy, pinned HLS.js dependency

**Files:**
- Create: `public/assets/dependency-loader.js`
- Create: `tests/dependency-loader.test.js`
- Modify: `public/index.html`
- Modify: `public/sw.js`

**Interfaces:**
- Expose `window.CinewireDependencies.createScriptLoader({src, readGlobal, createScript, appendScript})`.
- The returned loader shares one in-flight promise, resolves only when the expected global appears, and clears the promise on failure so a later call can retry.
- Pin HLS.js to `1.7.5`; load only for non-native HLS playback.

- [ ] **Step 1: Write Node tests** for shared concurrent loading, successful resolution and retry after script error; assert one script is appended for concurrent requests.
- [ ] **Step 2: Run the tests and verify failure before implementation.**
- [x] **Step 3: Implement the CommonJS/browser dependency loader and pass the new tests.**
- [x] **Step 4: Remove the synchronous HLS CDN script.** Add the local loader before the app script; asynchronously import the pinned HLS.js release only if native HLS is unavailable and the chosen stream requires HLS.
- [x] **Step 5: Preserve MP4, native-HLS and WebTorrent branches.** Guard the awaited dependency load against stale `streamSession`; do not mark HLS fallback candidates as dead merely because HLS.js was not loaded.
- [x] **Step 6: Re-run all Node tests.**

### Task 4: Featured controls and session-statistics correctness

**Files:**
- Modify: `public/index.html`
- Modify: `tests/frontend-performance-contract.test.js`

**Interfaces:**
- `updateHeroWatchlistButton()` runs when the locale changes and after hero reset; set `state.currentType` before refreshing the label.
- A Watchlist-only timer updates the duration value once per minute and self-cleans when the Watchlist is no longer active.
- Count one playback attempt per `playStream()` call, not per `attachStream()` candidate; use matching “attempts” copy in EN/DE.

- [ ] **Step 1: Add failing focused assertions** for localized hero labels, session-duration refresh/cleanup and one-attempt counting.
- [ ] **Step 2: Verify failure against current behavior.**
- [x] **Step 3: Implement the smallest state updates and timer cleanup.**
- [x] **Step 4: Re-run all Node tests.**

### Task 5: CI, docs and final audit review

**Files:**
- Create: `.github/workflows/quality.yml`
- Modify: `docs/superpowers/plans/2027-01-01-cinewire-full-system-hardening.md`
- Modify: `README.md`

- [x] **Step 1: Add GitHub Actions CI** for Node built-in tests, Python unit tests, Python `compileall`, and JSON validation for `vercel.json` and `public/manifest.webmanifest`.
- [x] **Step 2: Run the workflow on the PR branch and inspect every job log.** Latest run: 50 Node tests, 9 Python tests, Python compile and JSON manifests all passed.
- [x] **Step 3: Review the changed code and diff.** Manual source review completed. Independent Codex review could not run because the review service reported usage limits.
- [x] **Step 4: Update the audit checklist with actual test output and explicit remaining limitations (DNS pinning, visual browser QA, real-device playback).**
- [x] **Step 5: Open PR and document the outcome in Notion.**



## Execution result — 2027-01-01

**Pull request:** [#15 — Audit and harden frontend/backend reliability](https://github.com/murphieslaw23/syco23-lookmovie-resolver/pull/15)  
**Branch:** `audit/cinewire-full-system-hardening`  
**Latest verified commit:** `b1035d788cbf2af8154cbcec5a627ce3149e9d70`

### Verified checks

- GitHub Actions workflow `Quality`: success.
- Node tests: **50 passed, 0 failed** (includes existing browse/discovery tests, script loader tests, frontend contracts, inline app and local asset syntax checks).
- Python backend tests: **9 passed, 0 failed**.
- `python -m compileall -q api syco23-resolver`: success.
- `vercel.json` and `public/manifest.webmanifest` JSON validation: success.
- Vercel preview deployment for the latest PR commit: **READY**.
- Workflow no longer emits the Node.js 20 deprecation warning after upgrading checkout/setup-node/setup-python actions.

### Changes delivered

- Validate each stream redirect hop before contacting the target; reject malformed URLs, local/IP destinations, missing Location headers and excessive chains.
- Normalize trailing-dot and common local DNS suffixes in hostname screening.
- Remove the public hard-coded HMAC fallback; use `PROXY_SECRET` (preferred) or the TMDB key as a compatibility fallback, otherwise fail closed with HTTP 503.
- Lazy-load pinned HLS.js 1.7.5 only for confirmed non-native HLS playback; keep MP4, native HLS and WebTorrent paths separate.
- Keep Watchlist timing visible while open, clean up its timer on exit, and count one playback attempt per Play request.
- Synchronize featured Watchlist labels on locale changes and hero reset.
- Describe unified TMDB search as movies + series regardless of the active browse tab.
- Place session metrics outside the result list's ARIA list semantics and restore the Featured area when leaving Watchlist.
- Add a CI workflow for frontend tests, backend security tests, Python compilation and deployment-manifest validation.

### Remaining limitations / operational follow-up

- **DNS rebinding:** host validation rejects IP literals and common local-only names, but it does not resolve/pin DNS records. A hostname that resolves to a private address can still bypass hostname-only policy. Full DNS pinning needs a transport/resolver design that pins the checked address to the actual connection.
- **Browser QA:** no connected Browser context was available. No rendered desktop/tablet/mobile screenshots, screen-reader checks, iOS/Android install run, or live stream playback tests are claimed. Preview READY confirms deployment build success, not visual or functional browser acceptance.
- **Access control:** CORS remains permissive and the shared resolver access token remains optional for backward compatibility. Set `ACCESS_TOKEN` where unauthenticated resolver usage is not desired.
- **Proxy signing:** configure a stable Vercel `PROXY_SECRET` (recommended) or retain `TMDB_API_KEY` as fallback. If both are missing, signed stream URLs intentionally return 503.
- **Performance follow-up:** discovery rails still load concurrently on page entry; identical concurrent resolver misses are not coalesced; the main frontend remains a large inline document. These were identified but not changed because they need separate measurements and behavior-preserving refactors.
- **Independent review:** Codex PR review was unavailable due service usage limits; manual review and CI are complete.

**Merge/deploy state:** PR remains open; production `main` is unchanged. The PR branch has a successful preview build.
