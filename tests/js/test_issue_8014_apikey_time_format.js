/*
 * Issue #8014 — API Key「最近使用」不显示裸 Unix 时间戳。
 *
 * 回归背景：后端历史 last_used_at 为秒级 epoch 字符串，AccountView 的 fmtKeyTime
 * 仅调用 fmtLocalTime（只解析 ISO）导致原样输出整数；shell 也未桥接已有的
 * fmtTimestamp8（兼容秒/毫秒/ISO，固定 UTC+8）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/AccountView.vue'),
  'utf8'
);
const API = fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/js/api.js'), 'utf8');
const APP = fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/js/app.js'), 'utf8');
const TPL = VIEW.slice(0, VIEW.indexOf('<script'));

function fnBody(src, name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

function apiFn(src, name, deps) {
  const names = Object.keys(deps || {});
  const vals = names.map(function (k) {
    return deps[k];
  });
  return new Function(
    names.join(','),
    'return (' + fnBody(src, name) + ')'
  ).apply(null, vals);
}

const fmtLocalTime = apiFn(API, 'fmtLocalTime');
const fmtTimestamp8 = apiFn(API, 'fmtTimestamp8', {
  _format8FromMs: apiFn(API, '_format8FromMs'),
});
const G = { fmtLocalTime: fmtLocalTime, fmtTimestamp8: fmtTimestamp8 };
const fmtKeyTime = apiFn(VIEW, 'fmtKeyTime', { G: G });

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('ISO 时间格式化为 UTC+8 本地时间', function () {
  assert.strictEqual(fmtKeyTime('2026-10-27T07:33:08+00:00'), '2026-10-27 15:33:08');
});

check('秒级 epoch 字符串与数字均不显示裸整数', function () {
  assert.strictEqual(fmtKeyTime('1798169949'), '2026-12-25 11:39:09');
  assert.strictEqual(fmtKeyTime(1798169949), '2026-12-25 11:39:09');
});

check('毫秒级 epoch 同样正确格式化', function () {
  assert.strictEqual(fmtKeyTime('1798169949000'), '2026-12-25 11:39:09');
});

check('空值与 0/负值显示占位，不出现 1970', function () {
  assert.strictEqual(fmtKeyTime(null), '—');
  assert.strictEqual(fmtKeyTime(''), '—');
  assert.strictEqual(fmtKeyTime('0'), '—');
  assert.strictEqual(fmtKeyTime(0), '—');
  assert.strictEqual(fmtKeyTime('-1'), '—');
});

check('无 fmtTimestamp8 时回退 fmtLocalTime', function () {
  const fallback = apiFn(VIEW, 'fmtKeyTime', { G: { fmtLocalTime: fmtLocalTime } });
  assert.strictEqual(fallback('2026-10-27T07:33:08+00:00'), '2026-10-27 15:33:08');
  assert.strictEqual(fallback(''), '—');
});

check('shell 桥接 window.fmtTimestamp8 供 Vue 视图使用', function () {
  assert.ok(/window\.fmtTimestamp8\s*=\s*fmtTimestamp8/.test(APP), 'app.js 应桥接 fmtTimestamp8');
  assert.ok(/function fmtTimestamp8\(/.test(API), 'api.js 应定义 fmtTimestamp8');
});

check('空 last_used_at 显示「从未使用」占位', function () {
  assert.ok(/v-else/.test(TPL), '最近使用应补 v-else 分支');
  assert.ok(/t\('last_used_never'\)/.test(TPL), '空值应渲染 last_used_never 文案');
});

console.log('\n#8014 全部通过 (' + passed + '/7)');