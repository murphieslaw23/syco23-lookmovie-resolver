const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, '..', 'public/index.html'), 'utf8');

test('movie and series detail page has a dedicated accessible view', () => {
  assert.match(html, /id="detailView"[^>]*aria-labelledby="detailTitle"/);
  assert.match(html, /class="detail-cast" id="detailCast"/);
  assert.match(html, /id="btnDetails"/);
  assert.match(html, /function openDetailsPage\(\)/);
  assert.match(html, /function closeDetailsPage\(\)/);
});

test('detail view loads cast for the selected media type and title', () => {
  assert.match(html, /const kind = state\.currentType === 'tv' \? 'tv' : 'movie'/);
  assert.match(html, /api\('\/' \+ kind \+ '\/' \+ item\.id \+ '\/credits'\)/);
  assert.match(html, /detailRequestToken/);
});

test('TV season and episode controls are reused rather than duplicated', () => {
  assert.match(html, /appendChild\(el\('episodePicker'\)\)/);
  assert.match(html, /insertBefore\(el\('episodePicker'\)/);
});

test('detail playback remains reachable from a fixed safe-area-aware dock', () => {
  assert.match(html, /id="detailPlayDock"/);
  assert.match(html, /id="btnDetailDockPlay"/);
  assert.match(html, /btnDetailDockPlay.*?playStream\(\)/s);
  assert.match(html, /env\(safe-area-inset-bottom\)/);
  assert.match(html, /@media \(max-width:760px\)/);
  assert.match(html, /@media \(max-width:480px\)/);
});

test('detail navigation restores the prior browse view and supports Escape', () => {
  assert.match(html, /detailReturnView = state\.view/);
  assert.match(html, /state\.view = detailReturnView/);
  assert.match(html, /event\.key === 'Escape' && state\.view === 'detail'/);
});

test('detail return and locale switching preserve search context', () => {
  assert.match(html, /const returnToSearch = detailReturnView === 'search'/);
  assert.match(html, /returnToSearch\);/);
  assert.match(html, /if \(state\.view === 'detail'\)[\s\S]*?renderDetailPage\(state\.current\);[\s\S]*?return;/);
});
