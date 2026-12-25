/*
 * Runtimes engine list: row click opens the detail modal, while inline action
 * buttons (copy name, re-add, engine title) keep their own handler and must
 * stop propagation so they do not toggle the row click.
 *
 * Source-level guard (CI runs tests/js through Node, without mounting Vue):
 * the table row must bind openEngineDetail, every button inside the row must
 * use @click.stop, and openEngineDetail must populate the detail modal while
 * closeEngineDetail clears it.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/RuntimesView.vue'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function rowBlock() {
  // Current Runtimes UI renders engines as cards (rtv-grid rtv-ecard), not a table.
  const start = VIEW.indexOf('class="rtv-grid wb-runtime-cards"');
  assert.ok(start >= 0, 'missing filteredEngines card grid');
  const end = VIEW.indexOf('v-if="filteredEngines.length && PAGE_SIZE_OPTIONS.length', start);
  assert.ok(end > start, 'unterminated filteredEngines card grid');
  return VIEW.slice(start, end);
}

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('function not found: ' + name);
  let depth = 0;
  let started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') {
      depth++;
      started = true;
    } else if (VIEW[j] === '}') {
      depth--;
      if (started && depth === 0) return VIEW.slice(i, j + 1);
    }
  }
  throw new Error('unbalanced braces in ' + name);
}

check('engine list card opens detail modal on click', function () {
  const row = rowBlock();
  assert.ok(row.includes('v-for="rt in filteredEngines"'), 'card must iterate filteredEngines');
  assert.ok(
    row.includes('@click="openEngineDetail(rt.id)"'),
    'card must bind @click="openEngineDetail(rt.id)"',
  );
});

check('inline actions inside the card all stop propagation', function () {
  const row = rowBlock();
  const handlers = row.match(/@click(?:\.stop)?="[^"]*"/g) || [];
  assert.ok(handlers.length >= 3, 'expected open, copy and re-add handlers in card');
  const bubbled = handlers.filter((h) => !h.startsWith('@click.stop=') && h !== '@click="openEngineDetail(rt.id)"');
  assert.deepStrictEqual(bubbled, [], 'non-open inline handlers must stop propagation');
});

check('copy and re-add keep their own handlers with .stop', function () {
  const row = rowBlock();
  assert.ok(
    /@click\.stop="copyEngineName\(rt\)"/.test(row),
    'copy action must bind @click.stop="copyEngineName(rt)"',
  );
  assert.ok(
    /@click\.stop="readdEngine\(rt\)"/.test(row),
    're-add action must bind @click.stop="readdEngine(rt)"',
  );
});

check('openEngineDetail renders modal and falls back to API fetch', function () {
  const body = fnBody('openEngineDetail');
  assert.ok(/renderEngineDetail\(rt\)/.test(body), 'cached runtime must render detail');
  assert.ok(
    /engineDetail\.value = \{ loading: true \}/.test(body),
    'uncached runtime must set loading detail state before fetch',
  );
  assert.ok(
    /renderEngineDetail\(d\)/.test(body),
    'fetched runtime must render detail after API response',
  );
});

check('closeEngineDetail clears modal state', function () {
  const body = fnBody('closeEngineDetail');
  assert.ok(/engineDetail\.value = null/.test(body), 'close must clear engineDetail');
});

console.log('\nRuntimes row-click detail guards passed (' + passed + '/5)');