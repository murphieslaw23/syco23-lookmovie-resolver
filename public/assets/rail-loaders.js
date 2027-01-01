/* CINEWIRE discovery and recommendation rail loaders.
 * Loads the TMDB discovery lists and personal recommendations, then passes
 * the results to the shared rail controller.
 * Works as a browser classic script (window.CinewireRailLoaders) and as a
 * CommonJS module for standalone tests.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.CinewireRailLoaders = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const DISCOVERY_CONFIG = {
    movie: [
      { key: 'trending', path: '/trending/movie/week' },
      { key: 'popular', path: '/movie/popular' },
      { key: 'top-rated', path: '/movie/top_rated' },
      { key: 'current', path: '/movie/now_playing' },
    ],
    tv: [
      { key: 'trending', path: '/trending/tv/week' },
      { key: 'popular', path: '/tv/popular' },
      { key: 'top-rated', path: '/tv/top_rated' },
      { key: 'current', path: '/tv/on_the_air' },
    ],
  };

  // Build a TMDB page URL. Keep any existing query string intact.
  function pagePath(path, page) {
    const sep = path.includes('?') ? '&' : '?';
    return path + (page > 1 ? sep + 'page=' + page : '');
  }

  /**
   * Create the rail data loaders.
   * @param {object} deps
   * @param {{mode: string, history: Array, watchlist: Array}} deps.state Shared page state.
   * @param {function(string): Promise<object>} deps.api TMDB API helper.
   * @param {function(string, object=): string} deps.t Translation helper.
   * @param {object} deps.controller Rail controller from rail-controller.js.
   * @param {function(Array, string): Array} deps.validResults Rail result filter.
   * @param {function(object): string} deps.progressKey History key helper.
   * @param {function(object): string} deps.watchlistKey Watchlist key helper.
   */
  function create(deps) {
    const state = deps.state;
    const api = deps.api;
    const t = deps.t;
    const controller = deps.controller;
    const validResults = deps.validResults;
    const progressKey = deps.progressKey;
    const watchlistKey = deps.watchlistKey;

    async function fetchDiscoveryPage(item, mode, page) {
      const data = await api(pagePath(item.path, page));
      return { results: validResults(data.results, mode), totalPages: Math.max(1, Number(data.total_pages) || 1) };
    }

    async function loadDiscoveryRail(mode, item) {
      const entry = controller.load(item.key, { mode });
      const token = entry.request;
      try {
        const page = await fetchDiscoveryPage(item, mode, 1);
        if (controller.isStale(entry, token, mode)) return;
        if (!page.results.length) {
          controller.fail(item.key, t('discoveryEmpty'));
          return;
        }
        entry.fetchMore = async (current) => {
          const next = await fetchDiscoveryPage(item, mode, current.page + 1);
          if (controller.isStale(entry, token, mode)) return null;
          return next;
        };
        controller.show(item.key, { results: page.results, page: 1, totalPages: page.totalPages, mode });
      } catch (error) {
        if (controller.isStale(entry, token, mode)) return;
        controller.fail(item.key, t('discoveryLoadFailed'), () => {
          if (controller.isLive(entry, token, mode)) void loadDiscoveryRail(mode, item);
        });
      }
    }

    async function loadDiscovery(mode = state.mode) {
      controller.updateHeadings(mode);
      await Promise.all(DISCOVERY_CONFIG[mode].map((item) => loadDiscoveryRail(mode, item)));
    }

    function topHistoryGenre(history) {
      const counts = new Map();
      for (const item of history) {
        for (const id of item.genre_ids || []) counts.set(id, (counts.get(id) || 0) + 1);
      }
      let best = null;
      let bestCount = 0;
      for (const [id, count] of counts) {
        if (count > bestCount) { best = id; bestCount = count; }
      }
      return best;
    }

    function mergeRecommendationLists(lists, seen) {
      const merged = [];
      let added = true;
      let index = 0;
      while (added && merged.length < 40 && index < 20) {
        added = false;
        for (const list of lists) {
          const item = list[index];
          if (!item) continue;
          added = true;
          const key = item.media_type + ':' + item.id;
          if (seen.has(key)) continue;
          seen.add(key);
          merged.push(item);
        }
        index += 1;
      }
      return merged;
    }

    async function loadGenreFallback(mode, history) {
      const genre = topHistoryGenre(history.filter((item) => (item.media_type === 'tv' ? 'tv' : 'movie') === mode));
      if (!genre) return null;
      try {
        const data = await api('/discover/' + mode + '?with_genres=' + encodeURIComponent(String(genre)) + '&sort_by=popularity.desc&page=1');
        return validResults(data.results, mode);
      } catch (e) {
        return null;
      }
    }

    async function loadRecommendations(mode = state.mode) {
      const history = state.history
        .filter((item) => (item.media_type === 'tv' ? 'tv' : 'movie') === mode)
        .slice(0, 4);
      if (!history.length) {
        controller.clear('recommended');
        return;
      }
      const entry = controller.load('recommended', { mode });
      const token = entry.request;
      const lists = await Promise.all(history.map(async (item) => {
        const type = item.media_type === 'tv' ? 'tv' : 'movie';
        try {
          const data = await api('/' + type + '/' + item.id + '/recommendations');
          return validResults((data.results || []).map((row) => ({ ...row, media_type: row.media_type || type })), mode);
        } catch (e) { return []; }
      }));
      if (controller.isStale(entry, token, mode)) return;
      const seen = new Set(state.history.map((item) => progressKey(item)).concat(state.watchlist.map(watchlistKey)));
      const merged = mergeRecommendationLists(lists, seen);
      if (!merged.length) {
        const fallback = await loadGenreFallback(mode, state.history);
        if (controller.isStale(entry, token, mode)) return;
        if (fallback) {
          for (const item of fallback) {
            const key = item.media_type + ':' + item.id;
            if (seen.has(key)) continue;
            seen.add(key);
            merged.push(item);
            if (merged.length >= 30) break;
          }
        }
      }
      if (controller.isStale(entry, token, mode)) return;
      if (!merged.length) {
        controller.clear('recommended');
        return;
      }
      controller.show('recommended', { results: merged, mode });
    }

    return {
      loadDiscovery,
      loadRecommendations,
    };
  }

  return {
    create,
    pagePath,
  };
});
