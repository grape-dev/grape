/*
 * Issue #6501 — 引擎徽章呈现 dispatch_blocked（与认领链同尺子）+ 中英 i18n。
 *
 * 覆盖：
 *   1. DashboardView 消费 dispatch_blocked/reason/detail，分类文案区分「拒派中」/「暂不可派」；
 *   2. 被阻断徽章转黄（classifyEngineHealth 返回 yellow）；
 *   3. 中英语言包齐备原因码文案与数值 detail 模板；
 *   4. i18n cacheVer 已棘轮。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const DASH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/dashboard.json'), 'utf8')
);
const EN = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/dashboard.json'), 'utf8')
);
const INDEX = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/index.html'), 'utf8'
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

console.log('Issue #6501: 引擎徽章 dispatch_blocked 与中英 i18n');

check('DashboardView 消费 dispatch_blocked/reason/detail', () => {
  assert.ok(DASH.includes('dispatch_blocked'));
  assert.ok(DASH.includes('dispatch_block_reason'));
  assert.ok(DASH.includes('dispatch_block_detail'));
});

check('前端不再复制原因码分类数组，改为消费后端单映射字段', () => {
  assert.ok(!DASH.includes('DISPATCH_BLOCK_ANOMALY'));
  assert.ok(!DASH.includes('DISPATCH_BLOCK_UNAVAILABLE'));
  assert.ok(!DASH.includes('DISPATCH_BLOCK_EXECUTOR'));
  assert.ok(!DASH.includes('DISPATCH_BLOCK_CAPACITY'));
  assert.ok(DASH.includes('dispatch_block_label_key'));
  assert.ok(DASH.includes('dispatch_block_detail_key'));
  assert.ok(DASH.includes('dispatch_block_detail_params'));
});

check('classifyEngineHealth 对被阻断引擎返回黄徽章', () => {
  const i = DASH.indexOf('function classifyEngineHealth');
  const seg = DASH.slice(i, i + 700);
  assert.ok(seg.includes('dispatch_blocked === true'), '应读取 dispatch_blocked');
  assert.ok(seg.includes("'yellow'"), '阻断应转黄');
});

check('阻断文案与 detail 均走单一映射 key 的 i18n 渲染', () => {
  const i = DASH.indexOf('function dispatchBlockLabel');
  const j = DASH.indexOf('function engineReasonText');
  const seg = DASH.slice(i, j);
  assert.ok(seg.includes('dispatch_block_label_key'));
  assert.ok(seg.includes('dispatch_block_detail_key'));
  assert.ok(seg.includes('dispatch_block_detail_params'));
});

check('中英语言包覆盖后端单映射全部 label/detail key', () => {
  const pred = ['claim_predicate.py', 'dispatch_block_keys.py'].map((name) =>
    fs.readFileSync(
      path.join(ROOT, 'src/domains/runtime/engine', name),
      'utf8'
    )
  ).join('\n');
  const keys = new Set();
  for (const m of pred.matchAll(/"(engine_block(?:ed|_detail)_[a-z_]+)"/g)) {
    keys.add(m[1]);
  }
  assert.ok(keys.size >= 10, '应从 claim_predicate 映射解析出全部词条 key');
  keys.forEach((k) => {
    assert.ok(ZH[k], 'zh 缺少 ' + k);
    assert.ok(EN[k], 'en 缺少 ' + k);
  });
  assert.ok(ZH.engine_blocked_anomaly.includes('拒派中'));
  assert.ok(ZH.engine_blocked_executor.includes('暂不可派'));
  assert.ok(ZH.engine_block_detail_capacity.includes('{active}'));
  assert.ok(EN.engine_block_detail_capacity.includes('{max}'));
});

check('i18n cacheVer 棘轮已更新', () => {
  const m = /__I18N_CACHE_VER__\s*=\s*'(\d+)'/.exec(INDEX);
  assert.ok(m, 'shell/index.html 应有 __I18N_CACHE_VER__');
  assert.ok(parseInt(m[1], 10) >= 188,
    '新增语言包词条应 bump cacheVer（当前 ' + m[1] + '）');});

console.log('\n全部通过：' + passed + ' 项检查');