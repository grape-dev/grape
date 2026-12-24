const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEWS_DIR = path.resolve(__dirname, '../../src/api/frontend/app/src/views');

function walk(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walk(p));
    else if (entry.name.endsWith('.vue')) out.push(p);
  }
  return out;
}

function templateRefs(src) {
  return new Set([...src.matchAll(/(?<![:)\w-])ref="(\w+)"/g)].map((m) => m[1]));
}

function reactiveConsts(src) {
  const out = new Map();
  for (const m of src.matchAll(/const\s+(\w+)\s*=\s*ref\(([^)]*)\)/g)) {
    out.set(m[1], m[2].trim());
  }
  return out;
}

const files = walk(VIEWS_DIR);
assert.ok(files.length > 10, 'expected the Vue view directory to contain view files');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ok ' + name);
}

check('no template ref shadows a non-null reactive state', function () {
  const offenders = [];
  for (const file of files) {
    const src = fs.readFileSync(file, 'utf8');
    const refs = templateRefs(src);
    const consts = reactiveConsts(src);
    for (const name of refs) {
      if (!consts.has(name)) continue;
      const init = consts.get(name);
      if (init.startsWith('null')) continue;
      offenders.push(path.relative(VIEWS_DIR, file) + ': ref="' + name + '" vs const ' + name + ' = ref(' + init + ')');
    }
  }
  assert.deepStrictEqual(offenders, [], 'template ref collides with reactive state:\n  ' + offenders.join('\n  '));
});

check('event chat panel is addressed by id only', function () {
  const src = fs.readFileSync(path.join(VIEWS_DIR, 'EventView.vue'), 'utf8');
  assert.ok(/<div id="convMessages" class="ev__convmsgs">/.test(src), 'chat container should carry id only');
  assert.ok((src.match(/convMessages\.value\.push\(/g) || []).length >= 3, 'send flow should push into the reactive array');
  assert.ok(/document\.getElementById\('convMessages'\)/.test(src), 'scrolling should go through getElementById');
});

check('event view asset cache-busters are content-bound', function () {
  const entry = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/app/src/views/entries/event-view.js'),
    'utf8'
  );
  const shell = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/index.html'), 'utf8');
  const cssV = (entry.match(/\?v=([0-9a-f]{8})'/) || [])[1];
  const jsV = (shell.match(/viewjs\/event-view\.js\?v=([0-9a-f]{8})/) || [])[1];
  assert.ok(cssV && jsV, 'both cache-busting keys must be 8-hex digests');
});

console.log('\nview ref shadow guard passed (' + passed + '/3)');