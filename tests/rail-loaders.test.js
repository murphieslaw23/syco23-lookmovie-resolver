const test = require('node:test');
const assert = require('node:assert/strict');
const railKit = require('../public/assets/rail-controller.js');
const railLoadersKit = require('../public/assets/rail-loaders.js');
const { makeHarness, item } = require('./rail-test-helpers.js');

function makeLoaderHarness(apiHandler) {
  const rail = makeHarness();
  rail.state.history = [];
  rail.state.watchlist = [];
  const calls = [];
  const api = async (path) => {
    calls.push(path);
    if (!apiHandler) throw new Error('Unexpected API call: ' + path);
    return apiHandler(path);
  };
  const loaders = railLoadersKit.create({
    state: rail.state,
    api,
    t: (key) => 't:' + key,
    controller: rail.controller,
    validResults: railKit.validResults,
    progressKey: (entry) => (entry.media_type === 'tv' ? 'tv' : 'movie') + ':' + entry.id,
    watchlistKey: (entry) => (entry.media_type || 'movie') + ':' + entry.id,
  });
  return { ...rail, loaders, calls };
}

function until(predicate, message = 'condition') {
  return new Promise((resolve, reject) => {
    let tries = 0;
    const check = () => {
      if (predicate()) { resolve(); return; }
      tries += 1;
      if (tries > 100) { reject(new Error('Timed out waiting for ' + message)); return; }
      setTimeout(check, 0);
    };
    check();
  });
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

test('pagePath keeps existing query strings and adds page numbers after page 1', () => {
  assert.equal(railLoadersKit.pagePath('/trending/movie/week', 1), '/trending/movie/week');
  assert.equal(railLoadersKit.pagePath('/trending/movie/week', 2), '/trending/movie/week?page=2');
  assert.equal(railLoadersKit.pagePath('/discover/movie?with_genres=28', 1), '/discover/movie?with_genres=28');
  assert.equal(railLoadersKit.pagePath('/discover/movie?with_genres=28', 3), '/discover/movie?with_genres=28&page=3');
});

test('loadDiscovery fetches all movie rails and filters the results', async () => {
  const h = makeLoaderHarness((path) => {
    const responses = {
      '/trending/movie/week': {
        results: [
          { id: 1, poster_path: '/a.jpg' },
          { id: 1, poster_path: '/a.jpg' },
          { id: 2 },
          { id: 3, backdrop_path: '/c.jpg' },
        ],
        total_pages: 3,
      },
      '/movie/popular': { results: [{ id: 4, poster_path: '/d.jpg' }] },
      '/movie/top_rated': { results: [{ id: 5, poster_path: '/e.jpg' }], total_pages: '2' },
      '/movie/now_playing': { results: [{ id: 6, poster_path: '/f.jpg' }], total_pages: 0 },
    };
    return responses[path];
  });
  await h.loaders.loadDiscovery('movie');
  assert.deepEqual(h.calls, [
    '/trending/movie/week',
    '/movie/popular',
    '/movie/top_rated',
    '/movie/now_playing',
  ]);

  const trending = h.controller.entry('trending');
  assert.deepEqual(trending.results.map((row) => [row.id, row.media_type]), [[1, 'movie'], [3, 'movie']]);
  assert.equal(trending.page, 1);
  assert.equal(trending.totalPages, 3);
  assert.equal(trending.shown, 2);
  assert.equal(trending.rail.attrs['aria-busy'], 'false');
  assert.equal(trending.teaser.hidden, false);
  assert.deepEqual(h.teasers, [1, 4, 5, 6]);
  assert.deepEqual(h.cards, [3]);

  assert.equal(h.controller.entry('popular').totalPages, 1);
  assert.equal(h.controller.entry('top-rated').totalPages, 2);
  assert.equal(h.controller.entry('current').totalPages, 1);
  assert.equal(h.el('current-heading').textContent, 't:discoveryNowPlaying');
});

test('loadDiscovery uses the TV endpoints and the active mode by default', async () => {
  const h = makeLoaderHarness(() => ({ results: [{ id: 10, poster_path: '/x.jpg' }], total_pages: 1 }));
  h.state.mode = 'tv';
  await h.loaders.loadDiscovery();
  assert.deepEqual(h.calls, [
    '/trending/tv/week',
    '/tv/popular',
    '/tv/top_rated',
    '/tv/on_the_air',
  ]);
  for (const key of ['trending', 'popular', 'top-rated', 'current']) {
    const entry = h.controller.entry(key);
    assert.equal(entry.mode, 'tv');
    assert.deepEqual(entry.results.map((row) => [row.id, row.media_type]), [[10, 'tv']]);
    assert.equal(entry.teaser.hidden, false);
  }
  assert.equal(h.el('current-heading').textContent, 't:discoveryCurrentlyOnAir');
  assert.equal(h.el('current-caption').textContent, 't:discoveryOnAirCaption');
});

test('loadDiscovery shows an empty status when a rail has no usable results', async () => {
  const h = makeLoaderHarness(() => ({ results: [], total_pages: 1 }));
  await h.loaders.loadDiscovery('movie');
  const entry = h.controller.entry('trending');
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
  assert.equal(entry.rail.children.length, 1);
  assert.equal(entry.rail.children[0].textContent, 't:discoveryEmpty');
  assert.equal(entry.more.classList.contains('hidden'), true);
  assert.equal(entry.results.length, 0);
});

test('loadDiscovery shows an error with a working retry button', async () => {
  let attempts = 0;
  const h = makeLoaderHarness((path) => {
    if (path === '/trending/movie/week') {
      attempts += 1;
      if (attempts === 1) throw new Error('network failed');
      return { results: [{ id: 7, poster_path: '/7.jpg' }], total_pages: 1 };
    }
    return { results: [{ id: 8, poster_path: '/8.jpg' }], total_pages: 1 };
  });
  await h.loaders.loadDiscovery('movie');
  const entry = h.controller.entry('trending');
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
  assert.equal(entry.rail.children[0].textContent, 't:discoveryLoadFailed');
  const retry = entry.rail.children[1];
  assert.equal(retry.textContent, 't:discoveryRetry');
  assert.equal(entry.results.length, 0);

  retry.onclick();
  await until(() => entry.results.length === 1, 'discovery retry');
  assert.equal(attempts, 2);
  assert.deepEqual(entry.results.map((row) => row.id), [7]);
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
  assert.equal(entry.teaser.hidden, false);
  assert.deepEqual(h.controller.entry('popular').results.map((row) => row.id), [8]);
});

test('Show more fetches the next discovery page through the loader', async () => {
  const h = makeLoaderHarness((path) => {
    if (path === '/trending/movie/week') {
      return { results: Array.from({ length: 8 }, (_, i) => item(i + 1)), total_pages: 3 };
    }
    if (path === '/trending/movie/week?page=2') {
      return { results: [item(9), item(10), item(1)], total_pages: 3 };
    }
    return { results: [item(50)], total_pages: 1 };
  });
  await h.loaders.loadDiscovery('movie');
  const entry = h.controller.entry('trending');
  assert.equal(entry.shown, 6);

  await h.controller.showMore('trending');
  assert.equal(entry.shown, 8);

  await h.controller.showMore('trending');
  assert.ok(h.calls.includes('/trending/movie/week?page=2'));
  assert.equal(entry.page, 2);
  assert.equal(entry.totalPages, 3);
  assert.deepEqual(entry.results.map((row) => row.id), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
  assert.equal(entry.shown, 10);
});

test('a stale discovery response is ignored after a reload', async () => {
  const page = deferred();
  const h = makeLoaderHarness((path) => {
    if (path === '/trending/movie/week') return page.promise;
    return { results: [{ id: 20, poster_path: '/20.jpg' }], total_pages: 1 };
  });
  const pending = h.loaders.loadDiscovery('movie');
  await until(() => h.calls.length === 4, 'discovery requests');
  const fresh = h.controller.load('trending', { mode: 'movie' });
  page.resolve({ results: [item(1), item(2)], total_pages: 1 });
  await pending;
  assert.equal(fresh.results.length, 0);
  assert.equal(fresh.rail.children[0].textContent, 't:loading');
  assert.equal(fresh.rail.attrs['aria-busy'], 'true');
});

test('a stale discovery page-2 response makes fetchMore return null', async () => {
  const page2 = deferred();
  const h = makeLoaderHarness((path) => {
    if (path === '/trending/movie/week') {
      return { results: Array.from({ length: 8 }, (_, i) => item(i + 1)), total_pages: 2 };
    }
    if (path === '/trending/movie/week?page=2') return page2.promise;
    return { results: [item(50)], total_pages: 1 };
  });
  await h.loaders.loadDiscovery('movie');
  const entry = h.controller.entry('trending');
  await h.controller.showMore('trending');
  const pendingMore = h.controller.showMore('trending');
  await until(() => h.calls.includes('/trending/movie/week?page=2'), 'page 2 request');
  const fresh = h.controller.load('trending', { mode: 'movie' });
  page2.resolve({ results: [item(9)], total_pages: 2 });
  await pendingMore;
  assert.equal(fresh.page, 1);
  assert.equal(fresh.results.length, 0);
  assert.equal(fresh.rail.children[0].textContent, 't:loading');
});

test('loadRecommendations builds a round-robin list and filters seen titles', async () => {
  const h = makeLoaderHarness((path) => {
    const responses = {
      '/movie/1/recommendations': { results: [
        { id: 12, poster_path: '/12.jpg' },
        { id: 10, poster_path: '/10.jpg' },
        { id: 1, media_type: 'movie', poster_path: '/1.jpg' },
        { id: 15, poster_path: '/15.jpg' },
      ] },
      '/movie/2/recommendations': { results: [
        { id: 12, poster_path: '/12.jpg' },
        { id: 13, poster_path: '/13.jpg' },
        { id: 100, poster_path: '/100.jpg' },
        { id: 16, media_type: 'tv', poster_path: '/16.jpg' },
      ] },
      '/movie/3/recommendations': { results: [] },
      '/movie/4/recommendations': { results: [] },
    };
    return responses[path];
  });
  h.state.history = [
    { id: 1, media_type: 'movie', genre_ids: [28] },
    { id: 2, media_type: 'movie', genre_ids: [12] },
    { id: 3, media_type: 'movie', genre_ids: [] },
    { id: 4, media_type: 'movie', genre_ids: [] },
    { id: 5, media_type: 'movie', genre_ids: [] },
    { id: 9, media_type: 'tv', genre_ids: [28] },
  ];
  h.state.watchlist = [{ id: 100, media_type: 'movie' }];

  await h.loaders.loadRecommendations('movie');
  assert.deepEqual(h.calls, [
    '/movie/1/recommendations',
    '/movie/2/recommendations',
    '/movie/3/recommendations',
    '/movie/4/recommendations',
  ]);
  const entry = h.controller.entry('recommended');
  assert.equal(entry.mode, 'movie');
  assert.deepEqual(entry.results.map((row) => [row.id, row.media_type]), [
    [12, 'movie'],
    [10, 'movie'],
    [13, 'movie'],
    [15, 'movie'],
    [16, 'tv'],
  ]);
  assert.equal(entry.section.hidden, false);
  assert.equal(entry.visible, true);
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
  assert.equal(h.teasers[0], 12);
});

test('loadRecommendations caps merged lists at 40 results', async () => {
  const h = makeLoaderHarness((path) => {
    if (path === '/movie/1/recommendations') {
      return { results: Array.from({ length: 50 }, (_, i) => ({ id: 1000 + i, poster_path: '/a' + i + '.jpg' })) };
    }
    if (path === '/movie/2/recommendations') {
      return { results: Array.from({ length: 50 }, (_, i) => ({ id: 2000 + i, poster_path: '/b' + i + '.jpg' })) };
    }
    throw new Error('Unexpected API call: ' + path);
  });
  h.state.history = [
    { id: 1, media_type: 'movie', genre_ids: [] },
    { id: 2, media_type: 'movie', genre_ids: [] },
  ];
  await h.loaders.loadRecommendations('movie');
  const entry = h.controller.entry('recommended');
  assert.equal(entry.results.length, 40);
  assert.equal(entry.results[0].id, 1000);
  assert.equal(entry.results[1].id, 2000);
  assert.equal(entry.results[38].id, 1019);
  assert.equal(entry.results[39].id, 2019);
  assert.equal(entry.results.some((row) => row.id === 1020 || row.id === 2020), false);
});

test('loadRecommendations stops merging after 20 lookahead rounds', async () => {
  const h = makeLoaderHarness((path) => {
    assert.equal(path, '/movie/7/recommendations');
    return { results: Array.from({ length: 50 }, (_, i) => ({ id: 3000 + i, poster_path: '/c' + i + '.jpg' })) };
  });
  h.state.history = [{ id: 7, media_type: 'movie', genre_ids: [] }];
  await h.loaders.loadRecommendations('movie');
  const entry = h.controller.entry('recommended');
  assert.equal(entry.results.length, 20);
  assert.equal(entry.results[0].id, 3000);
  assert.equal(entry.results[19].id, 3019);
  assert.equal(entry.results.some((row) => row.id === 3020), false);
});

test('loadRecommendations uses the TV mode by default', async () => {
  const h = makeLoaderHarness((path) => {
    assert.equal(path, '/tv/9/recommendations');
    return { results: [{ id: 70, poster_path: '/70.jpg' }] };
  });
  h.state.mode = 'tv';
  h.state.history = [{ id: 9, media_type: 'tv', genre_ids: [] }];
  await h.loaders.loadRecommendations();
  const entry = h.controller.entry('recommended');
  assert.equal(entry.mode, 'tv');
  assert.deepEqual(entry.results.map((row) => [row.id, row.media_type]), [[70, 'tv']]);
  assert.equal(entry.section.hidden, false);
});

test('loadRecommendations falls back to the top history genre and caps at 30', async () => {
  const discoverPath = '/discover/movie?with_genres=28&sort_by=popularity.desc&page=1';
  const fallbackResults = [
    { id: 1, media_type: 'movie', poster_path: '/1.jpg' },
    { id: 200, media_type: 'movie', poster_path: '/200.jpg' },
    ...Array.from({ length: 35 }, (_, i) => ({ id: 300 + i, poster_path: '/g' + i + '.jpg' })),
    { id: 300, media_type: 'movie', poster_path: '/g0.jpg' },
    { id: 999 },
  ];
  const h = makeLoaderHarness((path) => {
    if (path === '/movie/2/recommendations') throw new Error('individual request failed');
    if (path.endsWith('/recommendations')) return { results: [] };
    if (path === discoverPath) return { results: fallbackResults };
    throw new Error('Unexpected API call: ' + path);
  });
  h.state.history = [
    { id: 1, media_type: 'movie', genre_ids: [28, 12] },
    { id: 2, media_type: 'movie', genre_ids: [28] },
    { id: 3, media_type: 'movie', genre_ids: [12] },
  ];
  h.state.watchlist = [{ id: 200, media_type: 'movie' }];

  await h.loaders.loadRecommendations('movie');
  assert.deepEqual(h.calls, [
    '/movie/1/recommendations',
    '/movie/2/recommendations',
    '/movie/3/recommendations',
    discoverPath,
  ]);
  const entry = h.controller.entry('recommended');
  assert.equal(entry.results.length, 30);
  assert.equal(entry.results[0].id, 300);
  assert.equal(entry.results[29].id, 329);
  assert.equal(entry.results.some((row) => [1, 200, 999].includes(row.id)), false);
  assert.equal(entry.section.hidden, false);
  assert.equal(h.teasers[0], 300);
});

test('loadRecommendations clears the rail when no matching history exists', async () => {
  const h = makeLoaderHarness(() => {
    throw new Error('Unexpected API call');
  });
  h.state.history = [{ id: 9, media_type: 'tv', genre_ids: [28] }];
  await h.loaders.loadRecommendations('movie');
  assert.equal(h.calls.length, 0);
  const entry = h.controller.entry('recommended');
  assert.equal(entry.results.length, 0);
  assert.equal(entry.visible, false);
  assert.equal(entry.section.hidden, true);
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
});

test('loadRecommendations clears the rail when no usable titles or genre remain', async () => {
  const noGenre = makeLoaderHarness(() => ({ results: [] }));
  noGenre.state.history = [{ id: 1, media_type: 'movie', genre_ids: [] }];
  await noGenre.loaders.loadRecommendations('movie');
  assert.deepEqual(noGenre.calls, ['/movie/1/recommendations']);
  assert.equal(noGenre.controller.entry('recommended').section.hidden, true);
  assert.equal(noGenre.controller.entry('recommended').results.length, 0);

  const discoverFails = makeLoaderHarness((path) => {
    if (path === '/movie/1/recommendations') return { results: [] };
    if (path.startsWith('/discover/movie?')) throw new Error('discover failed');
    throw new Error('Unexpected API call: ' + path);
  });
  discoverFails.state.history = [{ id: 1, media_type: 'movie', genre_ids: [28] }];
  await discoverFails.loaders.loadRecommendations('movie');
  assert.equal(discoverFails.calls.length, 2);
  assert.equal(discoverFails.controller.entry('recommended').section.hidden, true);
  assert.equal(discoverFails.controller.entry('recommended').results.length, 0);
});

test('a stale recommendation response is ignored after a reload', async () => {
  const pendingApi = deferred();
  const h = makeLoaderHarness(() => pendingApi.promise);
  h.state.history = [{ id: 1, media_type: 'movie', genre_ids: [28] }];
  const pending = h.loaders.loadRecommendations('movie');
  await until(() => h.calls.length === 1, 'recommendation request');
  const fresh = h.controller.load('recommended', { mode: 'movie' });
  pendingApi.resolve({ results: [item(50), item(51)] });
  await pending;
  assert.equal(fresh.results.length, 0);
  assert.equal(fresh.rail.children[0].textContent, 't:loading');
  assert.equal(fresh.rail.attrs['aria-busy'], 'true');
});

test('a stale genre fallback response is ignored after a reload', async () => {
  const fallback = deferred();
  const h = makeLoaderHarness((path) => {
    if (path === '/movie/1/recommendations') return { results: [] };
    if (path.startsWith('/discover/movie?')) return fallback.promise;
    throw new Error('Unexpected API call: ' + path);
  });
  h.state.history = [{ id: 1, media_type: 'movie', genre_ids: [28] }];
  const pending = h.loaders.loadRecommendations('movie');
  await until(() => h.calls.length === 2, 'genre fallback request');
  const fresh = h.controller.load('recommended', { mode: 'movie' });
  fallback.resolve({ results: [item(60)] });
  await pending;
  assert.equal(fresh.results.length, 0);
  assert.equal(fresh.rail.children[0].textContent, 't:loading');
  assert.equal(fresh.rail.attrs['aria-busy'], 'true');
});
