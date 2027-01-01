/* CINEWIRE shared rail controller.
 * One controller owns teaser rendering, card appending and Show more state for
 * every discovery rail and the recommendation rail.
 * Works as a browser classic script (window.CinewireRailController) and as a
 * CommonJS module for standalone tests.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.CinewireRailController = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const INITIAL_ENTRIES = 6;
  const MORE_ENTRIES = 6;

  // Keep only entries with an image, add the list mode when a row has no
  // media_type, and remove duplicates by media_type + id.
  function validResults(list, mode) {
    const seen = new Set();
    const out = [];
    for (const raw of list || []) {
      if (!raw || !raw.id || !(raw.poster_path || raw.backdrop_path)) continue;
      const item = raw.media_type === 'movie' || raw.media_type === 'tv' ? raw : { ...raw, media_type: mode };
      const key = item.media_type + ':' + item.id;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(item);
    }
    return out;
  }

  /**
   * Create a rail controller.
   * @param {object} deps
   * @param {{mode: string, view: string}} deps.state Shared page state.
   * @param {function(string): Element} deps.el Finds an element by id.
   * @param {Document} deps.document Document used for fragments and elements.
   * @param {function(object): Node} deps.buildTeaser Builds the large teaser card.
   * @param {function(object): Node} deps.buildCard Builds a poster card.
   * @param {function(string, object=): string} deps.t Translation helper.
   * @param {function(string, string=)} [deps.toast] Error toast helper.
   */
  function create(deps) {
    const state = deps.state;
    const el = deps.el;
    const doc = deps.document || (typeof document !== 'undefined' ? document : null);
    const buildTeaser = deps.buildTeaser;
    const buildCard = deps.buildCard;
    const t = deps.t;
    const toast = typeof deps.toast === 'function' ? deps.toast : function () {};

    const controller = {
      rails: new Map(),
      entry(key) {
        let entry = controller.rails.get(key);
        if (entry) return entry;
        entry = {
          key,
          rail: el('rail-' + key),
          teaser: el('teaser-' + key),
          more: el('more-' + key),
          section: key === 'recommended' ? el('recommended-section') : null,
          hideSection: key === 'recommended',
          mode: state.mode,
          results: [],
          page: 1,
          totalPages: 1,
          shown: 0,
          loading: false,
          visible: true,
          request: 0,
          fetchMore: null,
        };
        controller.rails.set(key, entry);
        return entry;
      },
      isCurrent(entry, request) {
        return controller.rails.get(entry.key) === entry && entry.request === request;
      },
      pageVisible(key) {
        return key !== 'recommended' || state.view === 'popular';
      },
      isLive(entry, request, mode) {
        return controller.isCurrent(entry, request) && state.mode === mode;
      },
      isStale(entry, request, mode) {
        if (!controller.isCurrent(entry, request)) return true;
        if (state.mode === mode) return false;
        controller.clear(entry.key);
        return true;
      },
      renderTeaser(entry, item) {
        if (!entry.teaser) return;
        entry.teaser.replaceChildren();
        if (!item) { entry.teaser.hidden = true; return; }
        entry.teaser.hidden = false;
        entry.teaser.appendChild(buildTeaser(item));
      },
      appendCards(entry, from, to) {
        const frag = doc.createDocumentFragment();
        for (let i = from; i < to && i < entry.results.length; i++) frag.appendChild(buildCard(entry.results[i]));
        entry.rail.appendChild(frag);
      },
      paint(entry) {
        entry.rail.replaceChildren();
        if (!entry.results.length) {
          controller.renderTeaser(entry, null);
          return;
        }
        controller.renderTeaser(entry, entry.results[0]);
        controller.appendCards(entry, 1, entry.shown);
      },
      setStatus(key, message, onRetry) {
        const entry = controller.entry(key);
        entry.rail.replaceChildren();
        const status = doc.createElement('p');
        status.className = 'discovery-status';
        status.setAttribute('role', 'status');
        status.setAttribute('aria-live', 'polite');
        status.setAttribute('aria-atomic', 'true');
        status.textContent = message;
        entry.rail.appendChild(status);
        if (typeof onRetry === 'function') {
          const retry = doc.createElement('button');
          retry.type = 'button';
          retry.className = 'btn btn-ghost discovery-retry';
          retry.textContent = t('discoveryRetry');
          retry.addEventListener('click', onRetry);
          entry.rail.appendChild(retry);
        }
        return entry;
      },
      updateMore(entry) {
        if (!entry.more) return;
        const hasMore = entry.visible && (entry.shown < entry.results.length || entry.page < entry.totalPages);
        entry.more.classList.toggle('hidden', !hasMore);
        entry.more.disabled = entry.loading;
        entry.more.textContent = entry.loading ? t('loading') : t('discoveryMore');
      },
      reset(entry) {
        entry.request += 1;
        entry.results = [];
        entry.page = 1;
        entry.totalPages = 1;
        entry.shown = 0;
        entry.loading = false;
        entry.fetchMore = null;
        if (entry.more) {
          entry.more.classList.add('hidden');
          entry.more.disabled = false;
          entry.more.textContent = t('discoveryMore');
        }
        controller.renderTeaser(entry, null);
      },
      load(key, options = {}) {
        const entry = controller.entry(key);
        controller.reset(entry);
        entry.mode = options.mode || state.mode;
        entry.visible = controller.pageVisible(key);
        entry.rail.setAttribute('aria-busy', 'true');
        controller.setStatus(key, t('loading'));
        return entry;
      },
      show(key, options) {
        const entry = controller.entry(key);
        const results = options.results || [];
        entry.mode = options.mode || entry.mode;
        entry.results = results;
        entry.page = options.page || 1;
        entry.totalPages = Math.max(1, Number(options.totalPages) || 1);
        entry.shown = Math.min(INITIAL_ENTRIES, results.length);
        entry.loading = false;
        entry.visible = controller.pageVisible(key) && results.length > 0;
        if (entry.hideSection && entry.section) entry.section.hidden = !entry.visible;
        if (!entry.hideSection || entry.visible) {
          controller.paint(entry);
        } else {
          entry.rail.replaceChildren();
          controller.renderTeaser(entry, null);
        }
        entry.rail.setAttribute('aria-busy', 'false');
        controller.updateMore(entry);
        return entry;
      },
      clear(key) {
        const entry = controller.entry(key);
        controller.reset(entry);
        entry.mode = state.mode;
        entry.visible = false;
        entry.rail.replaceChildren();
        entry.rail.setAttribute('aria-busy', 'false');
        if (entry.hideSection && entry.section) entry.section.hidden = true;
        return entry;
      },
      fail(key, message, onRetry) {
        const entry = controller.entry(key);
        entry.rail.setAttribute('aria-busy', 'false');
        controller.setStatus(key, message, onRetry);
        controller.updateMore(entry);
      },
      syncVisibility() {
        for (const entry of controller.rails.values()) {
          if (!entry.hideSection) continue;
          const show = controller.pageVisible(entry.key) && entry.results.length > 0;
          entry.visible = show;
          if (entry.section) entry.section.hidden = !show;
          if (!show) {
            entry.rail.replaceChildren();
            controller.renderTeaser(entry, null);
          } else if (!entry.rail.childElementCount) {
            controller.paint(entry);
          }
          controller.updateMore(entry);
        }
      },
      refreshTeasers() {
        for (const entry of controller.rails.values()) {
          if (!entry.visible || !entry.results.length || entry.mode !== state.mode) continue;
          controller.renderTeaser(entry, entry.results[0]);
        }
      },
      setVisibility(visible) {
        const discovery = el('discovery');
        if (discovery) discovery.hidden = !visible;
      },
      updateHeadings(mode = state.mode) {
        const isTv = mode === 'tv';
        const heading = el('current-heading');
        const caption = el('current-caption');
        if (heading) heading.textContent = t(isTv ? 'discoveryCurrentlyOnAir' : 'discoveryNowPlaying');
        if (caption) caption.textContent = t(isTv ? 'discoveryOnAirCaption' : 'discoveryNowPlayingCaption');
      },
      async showMore(key) {
        const entry = controller.entry(key);
        if (!entry.visible || entry.loading) return;
        const request = entry.request;
        if (entry.shown >= entry.results.length) {
          if (entry.page >= entry.totalPages || !entry.fetchMore) { controller.updateMore(entry); return; }
          entry.loading = true;
          controller.updateMore(entry);
          let next;
          try {
            next = await entry.fetchMore(entry);
          } catch (error) {
            if (!controller.isCurrent(entry, request)) return;
            entry.loading = false;
            controller.updateMore(entry);
            toast(error.message, 'err');
            return;
          }
          if (!controller.isCurrent(entry, request)) return;
          entry.loading = false;
          if (!next) { controller.updateMore(entry); return; }
          entry.page += 1;
          entry.totalPages = next.results.length
            ? Math.max(entry.page, Number(next.totalPages) || entry.page)
            : entry.page;
          if (next.results.length) entry.results = validResults(entry.results.concat(next.results), entry.mode);
        }
        const from = entry.shown;
        const to = Math.min(entry.shown + MORE_ENTRIES, entry.results.length);
        controller.appendCards(entry, from, to);
        entry.shown = to;
        controller.updateMore(entry);
      },
    };

    return controller;
  }

  return {
    create,
    validResults,
  };
});
