const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const htmlPath = path.join(root, 'public/index.html');
const html = fs.readFileSync(htmlPath, 'utf8');

test('all inline application scripts compile', () => {
  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)]
    .filter((match) => !/\bsrc\s*=/.test(match[1]) && match[2].trim());

  assert.ok(scripts.length > 0, 'expected at least one inline application script');
  scripts.forEach((match, index) => {
    assert.doesNotThrow(
      () => new vm.Script(match[2], { filename: htmlPath + '#inline-' + index }),
      'inline script ' + index + ' should compile',
    );
  });
});

test('all local frontend JavaScript assets compile', () => {
  const assetsDir = path.join(root, 'public/assets');
  const scripts = fs.readdirSync(assetsDir).filter((name) => name.endsWith('.js'));

  assert.ok(scripts.length > 0, 'expected local JavaScript assets');
  scripts.forEach((name) => {
    const file = path.join(assetsDir, name);
    assert.doesNotThrow(
      () => new vm.Script(fs.readFileSync(file, 'utf8'), { filename: file }),
      name + ' should compile',
    );
  });
});
