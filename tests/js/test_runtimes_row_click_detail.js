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
  const start = VIEW.indexOf('<div\n            v-for="rt in filteredEngines"');
  assert.ok(start >= 0, 'missing filteredEngines table row');
  const end = VIEW.indexOf('class="tiny-pager', start);
  assert.ok(end > start, 'unterminated filteredEngines table row');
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

check('engine list row opens detail modal on click', function () {
  const row = rowBlock();
  const openTag = row.slice(0, row.indexOf('>') + 1);
  assert.ok(openTag.indexOf('v-for="rt in filteredEngines"') >= 0, 'row must iterate filteredEngines');
  assert.ok(
    openTag.indexOf('@click="openEngineDetail(rt.id)"') >= 0,
    'row must bind @click="openEngineDetail(rt.id)"',
  );
});

check('no inline button inside the row lacks .stop', function () {
  const row = rowBlock();
  const controls = row.match(/<[a-z]+\b[^>]*@click[^>]*>/gi) || [];
  assert.ok(controls.length >= 3, 'expected card, copy and re-add click handlers in row');
  for (const tag of controls) {
    const m = tag.match(/@click(\.stop)?="([^"]*)"/);
    assert.ok(m, 'control must have an explicit @click handler: ' + tag);
    if (m[2] === 'openEngineDetail(rt.id)') continue;
    assert.ok(m[1] === '.stop', 'inline control handler must stop propagation: ' + tag);
  }
});

check('copy and re-add keep their own handlers with .stop', function () {
  const row = rowBlock();
  assert.ok(
    /@click\.stop="copyEngineName\(rt\)"/.test(row),
    'copy button must bind @click.stop="copyEngineName(rt)"',
  );
  assert.ok(
    /@click\.stop="readdEngine\(rt\)"/.test(row),
    're-add button must bind @click.stop="readdEngine(rt)"',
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