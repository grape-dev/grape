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

check('阻断文案区分拒派中（异常）与暂不可派（执行器/容量）', () => {
  assert.ok(DASH.includes("t('engine_blocked_anomaly')"));
  assert.ok(DASH.includes("t('engine_blocked_unavailable')"));
  assert.ok(DASH.includes("t('engine_blocked_executor')"));
  assert.ok(DASH.includes("t('engine_blocked_capacity')"));
});

check('classifyEngineHealth 对被阻断引擎返回黄徽章', () => {
  const i = DASH.indexOf('function classifyEngineHealth');
  const seg = DASH.slice(i, i + 700);
  assert.ok(seg.includes('dispatch_blocked === true'), '应读取 dispatch_blocked');
  assert.ok(seg.includes("'yellow'"), '阻断应转黄');
});

check('数值 detail 走 i18n 模板（并发/容量/心跳/健康分/连败）', () => {
  ['engine_block_detail_concurrency', 'engine_block_detail_capacity',
   'engine_block_detail_heartbeat', 'engine_block_detail_low_score',
   'engine_block_detail_consecutive'].forEach((k) => {
    assert.ok(DASH.includes("t('" + k + "'"), '应使用 ' + k);
  });
});

check('中英语言包齐备（原因码文案 + 数值 detail）', () => {
  const keys = [
    'engine_blocked_anomaly', 'engine_blocked_unavailable',
    'engine_blocked_executor', 'engine_blocked_capacity',
    'engine_block_detail_concurrency', 'engine_block_detail_capacity',
    'engine_block_detail_heartbeat', 'engine_block_detail_low_score',
    'engine_block_detail_consecutive', 'engine_block_detail_executor',
  ];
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