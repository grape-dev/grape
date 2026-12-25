/*
 * Runtimes device card: hosted engines must collapse offline rows and use the
 * status-derived `effective` flag for ✓ instead of the stale `healthy` flag.
 * Source-level guard (CI runs tests/js through Node, without mounting Vue).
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

function deviceCardBlock() {
  const start = VIEW.indexOf('class="rtv-wcard-engines"');
  assert.ok(start >= 0, 'missing device card hosted engines block');
  const end = VIEW.indexOf('<template v-else>—</template>', start);
  assert.ok(end > start, 'unterminated device card hosted engines block');
  return VIEW.slice(start, end);
}

check('device card no longer toggles ✓ from rt.healthy', function () {
  const block = deviceCardBlock();
  assert.ok(!/rt\.healthy\s*\?/.test(block), 'rt.healthy must not drive the checkmark');
});

check('device card renders effective engines and collapses offline rows', function () {
  const block = deviceCardBlock();
  assert.ok(block.includes('hostedOnlineEngines(d)'), 'online engines must use hostedOnlineEngines');
  assert.ok(block.includes('hostedOfflineEngines(d)'), 'offline engines must use hostedOfflineEngines');
  assert.ok(block.includes('<details'), 'offline engines must be collapsed in a details block');
  assert.ok(block.includes('label.offline_engines'), 'collapsed summary must be localized');
});

check('runtimeEffective prefers backend effective and falls back to derived health', function () {
  const i = VIEW.indexOf('function _runtimeEffective(');
  assert.ok(i >= 0, 'missing _runtimeEffective helper');
  const body = VIEW.slice(i, VIEW.indexOf('\n}', i) + 2);
  assert.ok(body.includes("typeof rt.effective === 'boolean'"), 'must prefer explicit effective flag');
  assert.ok(body.includes("rt.health === 'online'"), 'must fall back to derived health');
});

check('collapsed offline engine status is localized through healthLabel', function () {
  const block = deviceCardBlock();
  assert.ok(block.includes("healthLabel(rt.health || rt.status || 'offline')"),
    'offline engine status must use healthLabel with health-first derivation');
  assert.ok(!/\{\{\s*rt\.status\s*\|\|/.test(block),
    'must not render raw status enum in the offline engine row');
});

console.log('OK: ' + passed + ' runtimes device liveness checks passed');