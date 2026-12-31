# CINEWIRE UI/UX Quality Pass Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Improve the CINEWIRE discovery experience by making rankings faster, localized, accessible, and more reliable while fixing responsive featured-artwork defects.

**Architecture:** Keep the existing single-file HTML/CSS/vanilla-JavaScript frontend and current TMDB proxy. Improve the ranking rail lifecycle and semantics in place; do not introduce a framework, runtime dependency, or backend change.

**Tech Stack:** HTML, CSS, vanilla JavaScript, existing TMDB API proxy.

**Spec:** CINEWIRE product direction and responsive cinema experience documented in the CINEWIRE Notion production page.

## Global Constraints

- Public product identity remains CINEWIRE; do not expose SYCO23 / SYSTEM CORRUPT in public UI.
- Preserve the dark cinematic surface, warm ivory text, muted copper/amber accent, and editorial restraint.
- Preserve existing resolver, source-selection, language, watchlist, and playback behavior.
- Keep the implementation dependency-free and mobile-first.
- Do not claim browser-rendered QA unless the connected Browser context is available and the page is actually inspected.

## Review Focus

- Language switching must update all four discovery rails to the active TMDB locale.
- Switching Movies/Series while requests are in flight must not paint stale results.
- Each rail must finish independently even when one TMDB request is slow or fails.
- Failed ranking rails must expose a working retry action.
- The full-bleed featured poster must remain edge-to-edge at widths of 380px and below.
- Keyboard users must be able to focus and scroll horizontal discovery rails.

---

### Task 1: Discovery request lifecycle and locale

**Files:**
- Modify: `public/index.html`

- [x] Add regression assertions for concurrent loading and active-locale URL composition; verify they fail against current source.
- [x] Replace hard-coded English language query strings in discovery configuration with locale-neutral endpoint paths.
- [x] Extract an independently handled rail loader and run the four rail requests concurrently with `Promise.all`.
- [x] Preserve the existing request-generation and current-mode stale-response guards.
- [x] Add translated retry copy and retry only the failed rail.
- [x] Mark rails busy while loading and expose loading/empty/error status updates to assistive technology.
- [x] Re-run the regression assertions and inspect all changed source sections.

### Task 2: Responsive and accessible discovery presentation

**Files:**
- Modify: `public/index.html`

- [x] Add a desktop positioning context to the featured poster so its rating badge anchors to the artwork.
- [x] Override the legacy <=380px hero rule so it cannot reintroduce poster inset padding.
- [x] Give each discovery section a heading ID and each horizontal rail an accessible label and keyboard focus target.
- [x] Change the primary paginated section label to distinguish catalogue browsing from the “Most popular” ranking rail.
- [x] Re-run responsive and accessibility source assertions.

### Task 3: Verification and handoff

**Files:**
- Review: `public/index.html`
- Update: this plan's completion checklist.

- [x] Run fresh source-level regression checks against the branch contents.
- [x] Check duplicate IDs, translation keys, rail endpoint configuration, retry wiring, and stale-request guards.
- [x] Review the final diff for unrelated edits and public-brand leakage.
- [x] Record that browser-rendered QA remains unverified if the Browser context is unavailable.
- [x] Open PR #6, complete review and merge it after the approval workflow.


## Verification record — 2027-01-01

- Source-level regression contract: 7/7 checks passed on the updated branch after the recorded 0/7 RED baseline.
- Static HTML ID scan: passed; dynamic `heroRating` template is not part of the parsed static markup and replaces the initial poster children before use.
- Translation-key check for static markup: passed; 34 unique keys checked, none missing.
- TMDB configuration: all eight movie/series endpoint paths present; discovery paths inherit the active locale from the shared `api()` helper.
- Concurrency, stale-response guards, per-rail retry, `aria-busy`, region/heading relationships and mobile hero override: source-level checks passed.
- Browser-rendered responsive QA and real TMDB interaction QA: **not run**. The connected Browser context returned an originating-context error; the frontend testing workflow prohibits switching to a Playwright fallback without explicit permission.
- Deployment: GitHub's Vercel integration created a preview deployment for PR #6. The first attempt failed on the inherited `includeFiles` array schema; after changing it to a string glob, the preview reached **READY**. PR #6 was subsequently merged into `main` as merge commit `82ecbcf04b85ed204c5089aa24bf806a69b1b194`. Vercel production deployment `dpl_8Vzo46y2GisFgF197JrSnGFU2Eve` for that merge commit is **READY**. Browser-rendered responsive and live TMDB interaction QA remain outstanding.


## Post-merge status refresh — 2027-01-01

- PR #6: **MERGED** into `main` at `82ecbcf04b85ed204c5089aa24bf806a69b1b194`.
- Production deployment: **READY**, deployment ID `dpl_8Vzo46y2GisFgF197JrSnGFU2Eve`, commit `82ecbcf04b85ed204c5089aa24bf806a69b1b194`.
- Re-checked current `main` source: parallel ranking loading, locale-neutral endpoint configuration, all eight movie/series paths, keyboard focus, per-rail retry, <=380px hero override and unique static IDs all pass.
- Browser visual QA remains blocked by unavailable originating browser context. No claim of visual approval is made.
