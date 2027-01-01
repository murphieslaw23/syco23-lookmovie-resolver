const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, '../public/index.html'), 'utf8');

test('HLS.js is not a blocking page-start dependency and is pinned', () => {
  assert.doesNotMatch(html, /<script[^>]+hls\.js/i);
  assert.match(html, /HLS_SCRIPT_URL\s*=\s*['"]https:\/\/cdn\.jsdelivr\.net\/npm\/hls\.js@1\.7\.5\/dist\/hls\.min\.js['"]/);
  assert.match(html, /createScriptLoader\(/);
});

test('native HLS is checked before loading the HLS.js runtime', () => {
  const start = html.indexOf('async function attachStream(');
  const end = html.indexOf('\nfunction setMode(', start);
  assert.ok(start >= 0 && end > start, 'attachStream should be present');
  const attach = html.slice(start, end);
  assert.ok(attach.indexOf("video.canPlayType('application/vnd.apple.mpegurl')") < attach.indexOf('await loadHls()'));
});

test('playback attempts count once per play request, not per fallback attachment', () => {
  const playStart = html.indexOf('async function playStream(');
  const attachStart = html.indexOf('async function attachStream(');
  const attachEnd = html.indexOf('\nfunction setMode(', attachStart);
  assert.match(html.slice(playStart, attachStart), /sessionStats\.playbackAttempts\s*\+=\s*1/);
  assert.doesNotMatch(html.slice(attachStart, attachEnd), /sessionStats\.playbackAttempts\s*\+=/);
});

test('featured Watchlist label refreshes when the UI language changes', () => {
  const start = html.indexOf('function applyLanguage()');
  const end = html.indexOf('\nfunction setLang(', start);
  assert.ok(start >= 0 && end > start, 'applyLanguage should be present');
  assert.match(html.slice(start, end), /updateHeroWatchlistButton\(\)/);
});

test('Watchlist session duration updates while visible and ticker self-cleans on exit', () => {
  assert.match(html, /function startSessionStatsTicker\(\)/);
  assert.match(html, /state\.view !== 'watchlist'[\s\S]{0,180}stopSessionStatsTicker\(\)/);
  assert.match(html, /startSessionStatsTicker\(\);[\s\S]{0,120}if \(!items\.length\)/);
});

test('mobile layout retains safe-area navigation and compact breakpoints', () => {
  assert.match(html, /@media \(max-width: 720px\)/);
  assert.match(html, /@media \(max-width: 520px\)/);
  assert.match(html, /@media \(max-width: 380px\)/);
  assert.match(html, /padding-bottom:[^;]*env\(safe-area-inset-bottom\)/);
  assert.match(html, /mobile-nav \{ position: fixed/);
});

test('HLS.js is requested only after the selected stream is identified as HLS', () => {
  const start = html.indexOf('async function attachStream(');
  const end = html.indexOf('\nfunction setMode(', start);
  const attach = html.slice(start, end);
  const typeGate = attach.indexOf('if (!isHlsStream)');
  const loader = attach.indexOf('await loadHls()');
  assert.ok(typeGate >= 0 && loader > typeGate, 'unknown stream types must be rejected before importing HLS.js');
  assert.match(attach.slice(0, loader), /streamType === 'hls'[\s\S]*?\.m3u8/);
});

test('leaving Watchlist stops its ticker and restores the featured area', () => {
  const browseStart = html.indexOf('function openBrowseMode(');
  const browseEnd = html.indexOf('\nfunction openWatchlist(', browseStart);
  const watchStart = browseEnd;
  const watchEnd = html.indexOf('\nfunction pluralNoun(', watchStart);
  const browse = html.slice(browseStart, browseEnd);
  const watch = html.slice(watchStart, watchEnd);
  assert.match(browse, /state\.view = 'popular';[\s\S]{0,80}stopSessionStatsTicker\(\)/);
  assert.match(watch, /state\.view = 'popular';\s*stopSessionStatsTicker\(\)/);
  assert.match(watch, /state\.view = 'popular';[\s\S]{0,80}el\('hero'\)\.hidden = false;/);
});

test('unified movie and series search is described independently of the browse tab', () => {
  const start = html.indexOf('function updateBrowseControls()');
  const end = html.indexOf('\nasync function loadGenres(', start);
  const controls = html.slice(start, end);
  assert.match(controls, /searchPlaceholderAll/);
  assert.match(controls, /searchAriaAll/);
  assert.doesNotMatch(controls, /searchPlaceholderSeries|searchPlaceholderMovie/);
});

test('session statistics sit outside the ARIA result list', () => {
  assert.match(html, /id="sessionStatsMount"[^>]*><\/div>\s*<div class="grid" id="grid" role="list">/);
  assert.match(html, /sessionStatsMount'\)\.replaceChildren\(renderSessionStats\(\)\)/);
  assert.doesNotMatch(html, /gridEl\.appendChild\(renderSessionStats\(\)\)/);
});

test('public backend metadata and docs use the CINEWIRE product identity', () => {
  const repoRoot = path.join(__dirname, '..');
  const api = fs.readFileSync(path.join(repoRoot, 'api/index.py'), 'utf8');
  const local = fs.readFileSync(path.join(repoRoot, 'syco23-resolver/app.py'), 'utf8');
  const resolver = fs.readFileSync(path.join(repoRoot, 'api/_resolvers.py'), 'utf8');
  const shared = fs.readFileSync(path.join(repoRoot, 'api/_backend_shared.py'), 'utf8');
  const localReadme = fs.readFileSync(path.join(repoRoot, 'syco23-resolver/README.md'), 'utf8');

  assert.match(api, /FastAPI\(title="CINEWIRE Stream Resolver"/);
  assert.match(local, /FastAPI\(title="CINEWIRE Stream Resolver"/);
  assert.match(shared, /CINEWIRE — shared FastAPI backend helpers/);
  assert.match(localReadme, /^# CINEWIRE — Stream Resolver/m);
  for (const source of [api, local, resolver, shared, localReadme]) {
    assert.doesNotMatch(source, /SYSTEM CORRUPT|SYCO23/);
  }
  assert.match(shared, /"service": "cinewire-resolver"/);
});
