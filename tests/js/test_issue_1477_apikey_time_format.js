const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/AccountView.vue'), 'utf8');
const BACKEND = fs.readFileSync(path.join(ROOT, 'src/domains/mgmt/routes/settings.py'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('渲染走 fmtKeyTime（不再原样输出）', function () {
  assert.ok(/t\('created'\) \}\}: \{\{ fmtKeyTime\(k\.created_at\) \}\}/.test(VIEW), 'created_at 应走 fmtKeyTime');
  assert.ok(/fmtKeyTime\(k\.last_used_at\)/.test(VIEW), 'last_used_at 应走 fmtKeyTime');
  assert.ok(!/\{\{ k\.created_at \|\| '—' \}\}/.test(VIEW), '不应再原样渲染 created_at');
});

check('fmtKeyTime 本地化 + 空值占位', function () {
  const i = VIEW.indexOf('function fmtKeyTime(');
  assert.ok(i > 0, '应有 fmtKeyTime');
  const b = VIEW.slice(i, i + 400);
  assert.ok(/G\.fmtLocalTime/.test(b), '应使用 G.fmtLocalTime');
  assert.ok(/return '—'/.test(b), '空值应显示 —');
});

check('后端职责：归一为 UTC ISO', function () {
  assert.ok(/normalize_event_time/.test(BACKEND), '后端应继续归一化时间');
});

console.log('\n#1477 全部通过 (' + passed + '/3)');