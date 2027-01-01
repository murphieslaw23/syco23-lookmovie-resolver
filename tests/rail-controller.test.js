const test = require('node:test');
const assert = require('node:assert/strict');
const railKit = require('../public/assets/rail-controller.js');
const { makeHarness, item } = require('./rail-test-helpers.js');

test('validResults keeps imaged items, adds media_type and removes duplicates', () => {
  const list = railKit.validResults([
    { id: 1, poster_path: '/a.jpg' },
    { id: 1, poster_path: '/a.jpg' },
    { id: 2, media_type: 'tv', backdrop_path: '/b.jpg' },
    { id: 3 },
    { id: 4, media_type: 'person', poster_path: '/c.jpg' },
    null,
  ], 'movie');
  assert.deepEqual(list.map((row) => [row.id, row.media_type]), [
    [1, 'movie'],
    [2, 'tv'],
    [4, 'movie'],
  ]);
});

test('load shows a loading status and show renders a teaser plus five cards', () => {
  const { controller, ids, teasers, cards } = makeHarness();
  const entry = controller.load('trending', { mode: 'movie' });
  assert.equal(entry.rail.attrs['aria-busy'], 'true');
  assert.equal(entry.rail.children[0].textContent, 't:loading');
  assert.equal(entry.more.classList.contains('hidden'), true);

  controller.show('trending', {
    results: Array.from({ length: 8 }, (_, i) => item(i + 1)),
    page: 1,
    totalPages: 2,
    mode: 'movie',
  });
  assert.equal(entry.teaser.hidden, false);
  assert.deepEqual(teasers, [1]);
  assert.deepEqual(cards, [2, 3, 4, 5, 6]);
  assert.equal(entry.shown, 6);
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
  assert.equal(entry.more.classList.contains('hidden'), false);
  assert.equal(entry.more.textContent, 't:discoveryMore');
  assert.ok(ids['teaser-trending']);
});

test('show more appends saved entries, fetches the next page and removes duplicates', async () => {
  const { controller, cards } = makeHarness();
  controller.load('trending', { mode: 'movie' });
  controller.show('trending', {
    results: Array.from({ length: 8 }, (_, i) => item(i + 1)),
    totalPages: 2,
    mode: 'movie',
  });
  const entry = controller.entry('trending');

  await controller.showMore('trending');
  assert.deepEqual(cards, [2, 3, 4, 5, 6, 7, 8]);
  assert.equal(entry.shown, 8);

  entry.fetchMore = async () => ({
    results: [item(9), item(10), item(1)],
    totalPages: 3,
  });
  await controller.showMore('trending');
  assert.equal(entry.page, 2);
  assert.equal(entry.totalPages, 3);
  assert.deepEqual(entry.results.map((row) => row.id), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
  assert.deepEqual(cards.slice(-2), [9, 10]);
  assert.equal(entry.shown, 10);
});

test('show more resets loading and reports fetch errors', async () => {
  const { controller, toasts } = makeHarness();
  controller.load('popular', { mode: 'movie' });
  controller.show('popular', {
    results: Array.from({ length: 6 }, (_, i) => item(i + 1)),
    totalPages: 2,
    mode: 'movie',
  });
  const entry = controller.entry('popular');
  entry.fetchMore = async () => { throw new Error('network failed'); };

  await controller.showMore('popular');
  assert.equal(entry.loading, false);
  assert.equal(entry.more.disabled, false);
  assert.equal(entry.more.textContent, 't:discoveryMore');
  assert.deepEqual(toasts, [['network failed', 'err']]);
});

test('a stale show more response is ignored after a reload', async () => {
  const { controller } = makeHarness();
  const entry = controller.load('popular', { mode: 'movie' });
  controller.show('popular', {
    results: Array.from({ length: 6 }, (_, i) => item(i + 1)),
    totalPages: 2,
    mode: 'movie',
  });
  let release;
  entry.fetchMore = () => new Promise((resolve) => { release = resolve; });
  const pending = controller.showMore('popular');
  await Promise.resolve();
  controller.load('popular', { mode: 'movie' });
  release({ results: [item(7)], totalPages: 2 });
  await pending;
  assert.equal(entry.results.length, 0);
  assert.equal(entry.rail.children[0].textContent, 't:loading');
});

test('a mode change marks old entries stale and clears the rail', () => {
  const { controller, state } = makeHarness();
  controller.load('trending', { mode: 'movie' });
  controller.show('trending', { results: [item(1)], totalPages: 1, mode: 'movie' });
  const entry = controller.entry('trending');
  const staleRequest = entry.request;
  state.mode = 'tv';
  assert.equal(controller.isStale(entry, staleRequest, 'movie'), true);
  assert.equal(entry.results.length, 0);
  assert.equal(entry.teaser.hidden, true);
  assert.equal(controller.isLive(entry, staleRequest, 'tv'), false);
});

test('recommendation visibility follows the current view', () => {
  const { controller, state } = makeHarness();
  controller.load('recommended', { mode: 'movie' });
  controller.show('recommended', {
    results: [item(20), item(21)],
    totalPages: 1,
    mode: 'movie',
  });
  const entry = controller.entry('recommended');
  assert.equal(entry.section.hidden, false);
  assert.equal(entry.visible, true);

  state.view = 'search';
  controller.syncVisibility();
  assert.equal(entry.section.hidden, true);
  assert.equal(entry.visible, false);
  assert.equal(entry.rail.children.length, 0);

  state.view = 'popular';
  controller.syncVisibility();
  assert.equal(entry.section.hidden, false);
  assert.equal(entry.visible, true);
  assert.deepEqual(entry.rail.children.map((row) => row.card), [21]);
});

test('refreshTeasers rebuilds visible teasers in the active mode', () => {
  const { controller, state, teasers } = makeHarness();
  controller.load('top-rated', { mode: 'movie' });
  controller.show('top-rated', { results: [item(5), item(6)], totalPages: 1, mode: 'movie' });
  controller.refreshTeasers();
  assert.deepEqual(teasers, [5, 5]);

  state.mode = 'tv';
  controller.refreshTeasers();
  assert.deepEqual(teasers, [5, 5]);
});

test('updateHeadings and setVisibility update the discovery UI', () => {
  const { controller, state, el } = makeHarness();
  controller.updateHeadings('movie');
  assert.equal(el('current-heading').textContent, 't:discoveryNowPlaying');
  assert.equal(el('current-caption').textContent, 't:discoveryNowPlayingCaption');

  controller.updateHeadings('tv');
  assert.equal(el('current-heading').textContent, 't:discoveryCurrentlyOnAir');
  assert.equal(el('current-caption').textContent, 't:discoveryOnAirCaption');

  state.mode = 'tv';
  controller.updateHeadings();
  assert.equal(el('current-heading').textContent, 't:discoveryCurrentlyOnAir');

  controller.setVisibility(false);
  assert.equal(el('discovery').hidden, true);
  controller.setVisibility(true);
  assert.equal(el('discovery').hidden, false);
});

test('fail shows a retry button and clear hides the section', () => {
  const { controller } = makeHarness();
  controller.load('recommended', { mode: 'movie' });
  controller.clear('recommended');
  assert.equal(controller.entry('recommended').section.hidden, true);

  controller.load('trending', { mode: 'movie' });
  let retried = 0;
  controller.fail('trending', 'could not load', () => { retried += 1; });
  const entry = controller.entry('trending');
  assert.equal(entry.rail.attrs['aria-busy'], 'false');
  assert.equal(entry.rail.children[0].textContent, 'could not load');
  entry.rail.children[1].onclick();
  assert.equal(retried, 1);
});

test('optional teaser, more button and section nodes do not crash the controller', () => {
  const { controller, state } = makeHarness({
    missingIds: ['teaser-trending', 'more-trending', 'recommended-section'],
  });
  controller.load('trending', { mode: 'movie' });
  controller.show('trending', { results: [item(1), item(2)], totalPages: 1, mode: 'movie' });
  assert.equal(controller.entry('trending').shown, 2);

  controller.load('recommended', { mode: 'movie' });
  controller.show('recommended', { results: [item(3)], totalPages: 1, mode: 'movie' });
  state.view = 'search';
  controller.syncVisibility();
  controller.clear('recommended');
  assert.equal(controller.entry('recommended').section, null);
});
