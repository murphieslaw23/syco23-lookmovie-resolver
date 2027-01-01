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

- [ ] **Step 1: Write tests first.** Cover blocked private/IP-literal redirect target (assert no request to it), accepted relative redirect, accepted public redirect chain, missing Location handling and over-limit/loop failure. Use `httpx.MockTransport`.
- [ ] **Step 2: Run tests and verify the unsafe redirect test fails against the old implementation.**
- [ ] **Step 3: Implement the helper.** Close every intermediate redirect response; preserve the final streamed response for the existing playlist/segment handlers. Close the client if the helper raises.
- [ ] **Step 4: Route `_proxy_stream` through the helper and keep the client configured for explicit redirect handling.**
- [ ] **Step 5: Run all Python security tests.**

### Task 2: Fail closed when Vercel signing secret is absent

**Files:**
- Modify: `api/index.py`
- Modify: `syco23-resolver/.env.example`
- Modify: `README.md`
- Modify: `tests/test_backend_proxy_security.py`

**Interfaces:**
- Proxy signing secret is `PROXY_SECRET` when set, otherwise `TMDB_API_KEY`; otherwise it is empty.
- `_sign` must raise `HTTPException(503)` with a safe operator-facing message when empty.
- `_valid_sig` must reject all signatures when empty.

- [ ] **Step 1: Add failing tests** for the empty-secret signing and validation cases.
- [ ] **Step 2: Run tests and confirm they fail against the hard-coded fallback.**
- [ ] **Step 3: Remove the constant fallback and implement fail-closed behavior.**
- [ ] **Step 4: Document a generated stable `PROXY_SECRET` in the environment example and deployment README.**
- [ ] **Step 5: Re-run Python security tests and compile the backend modules.**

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
- [ ] **Step 3: Implement the CommonJS/browser dependency loader and pass the new tests.**
- [ ] **Step 4: Remove the synchronous HLS CDN script.** Add the local loader before the app script; asynchronously import the pinned HLS.js release only if native HLS is unavailable and the chosen stream requires HLS.
- [ ] **Step 5: Preserve MP4, native-HLS and WebTorrent branches.** Guard the awaited dependency load against stale `streamSession`; do not mark HLS fallback candidates as dead merely because HLS.js was not loaded.
- [ ] **Step 6: Re-run all Node tests.**

### Task 4: Featured controls and session-statistics correctness

**Files:**
- Modify: `public/index.html`
- Modify: `tests/dependency-loader.test.js` or a focused new frontend-state test.

**Interfaces:**
- `updateHeroWatchlistButton()` runs when the locale changes and after hero reset; set `state.currentType` before refreshing the label.
- A Watchlist-only timer updates the duration value once per minute and self-cleans when the Watchlist is no longer active.
- Count one playback attempt per `playStream()` call, not per `attachStream()` candidate; use matching “attempts” copy in EN/DE.

- [ ] **Step 1: Add failing focused assertions** for localized hero labels, session-duration refresh/cleanup and one-attempt counting.
- [ ] **Step 2: Verify failure against current behavior.**
- [ ] **Step 3: Implement the smallest state updates and timer cleanup.**
- [ ] **Step 4: Re-run all Node tests.**

### Task 5: CI, docs and final audit review

**Files:**
- Create: `.github/workflows/quality.yml`
- Modify: `docs/superpowers/plans/2027-01-01-cinewire-full-system-hardening.md`
- Modify: `README.md`

- [ ] **Step 1: Add GitHub Actions CI** for Node built-in tests, Python unit tests, Python `compileall`, and JSON validation for `vercel.json` and `public/manifest.webmanifest`.
- [ ] **Step 2: Run the workflow on the PR branch and inspect every job log.**
- [ ] **Step 3: Review all changed files and diff for regressions, stale comments, secret leakage and public-brand leakage.**
- [ ] **Step 4: Update the audit checklist with actual test output and explicit remaining limitations (DNS pinning, visual browser QA, real-device playback).**
- [ ] **Step 5: Open PR and document the outcome in Notion.**

