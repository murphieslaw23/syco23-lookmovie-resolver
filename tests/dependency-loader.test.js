const test = require('node:test');
const assert = require('node:assert/strict');
const { createScriptLoader } = require('../public/assets/dependency-loader.js');

function createHarness() {
  let globalValue = null;
  const scripts = [];
  const load = createScriptLoader({
    src: 'https://cdn.example/library.min.js',
    readGlobal: () => globalValue,
    createScript: () => ({ src: '', async: false, onload: null, onerror: null }),
    appendScript: (script) => scripts.push(script),
  });
  return {
    load,
    scripts,
    setGlobal(value) { globalValue = value; },
  };
}

test('concurrent calls share one asynchronous script request', async () => {
  const harness = createHarness();
  const first = harness.load();
  const second = harness.load();

  assert.equal(harness.scripts.length, 1);
  assert.equal(harness.scripts[0].async, true);
  assert.equal(harness.scripts[0].src, 'https://cdn.example/library.min.js');

  const library = { ready: true };
  harness.setGlobal(library);
  harness.scripts[0].onload();
  const [a, b] = await Promise.all([first, second]);
  assert.equal(a, library);
  assert.equal(b, library);
});

test('already available global avoids injecting a script', async () => {
  const harness = createHarness();
  const library = { native: true };
  harness.setGlobal(library);
  assert.equal(await harness.load(), library);
  assert.equal(harness.scripts.length, 0);
});

test('a failed load can be retried', async () => {
  const harness = createHarness();
  const first = harness.load();
  harness.scripts[0].onerror();
  await assert.rejects(first, /Unable to load script/);

  const second = harness.load();
  assert.equal(harness.scripts.length, 2);
  const library = { retry: true };
  harness.setGlobal(library);
  harness.scripts[1].onload();
  assert.equal(await second, library);
});

test('load rejects if script loads without exporting the expected global', async () => {
  const harness = createHarness();
  const pending = harness.load();
  harness.scripts[0].onload();
  await assert.rejects(pending, /without exposing its expected global/);
});
