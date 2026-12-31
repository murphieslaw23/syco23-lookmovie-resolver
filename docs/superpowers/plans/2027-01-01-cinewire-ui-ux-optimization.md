# CINEWIRE UI/UX Quality Pass Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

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

- [ ] Add regression assertions for concurrent loading and active-locale URL composition; verify they fail against current source.
- [ ] Replace hard-coded English language query strings in discovery configuration with locale-neutral endpoint paths.
- [ ] Extract an independently handled rail loader and run the four rail requests concurrently with `Promise.all`.
- [ ] Preserve the existing request-generation and current-mode stale-response guards.
- [ ] Add translated retry copy and retry only the failed rail.
- [ ] Mark rails busy while loading and expose loading/empty/error status updates to assistive technology.
- [ ] Re-run the regression assertions and inspect all changed source sections.

### Task 2: Responsive and accessible discovery presentation

**Files:**
- Modify: `public/index.html`

- [ ] Add a desktop positioning context to the featured poster so its rating badge anchors to the artwork.
- [ ] Override the legacy <=380px hero rule so it cannot reintroduce poster inset padding.
- [ ] Give each discovery section a heading ID and each horizontal rail an accessible label and keyboard focus target.
- [ ] Change the primary paginated section label to distinguish catalogue browsing from the “Most popular” ranking rail.
- [ ] Re-run responsive and accessibility source assertions.

### Task 3: Verification and handoff

**Files:**
- Review: `public/index.html`
- Update: this plan's completion checklist.

- [ ] Run fresh source-level regression checks against the branch contents.
- [ ] Check duplicate IDs, translation keys, rail endpoint configuration, retry wiring, and stale-request guards.
- [ ] Review the final diff for unrelated edits and public-brand leakage.
- [ ] Record that browser-rendered QA remains unverified if the Browser context is unavailable.
- [ ] Open a reviewable PR; do not merge without a separate approval.
