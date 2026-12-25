/*
 * Issue #4236 — 流水线页表格空态（源码级断言）
 *
 *   1. pagePipes 为空时渲染空态行（colspan=8），不影响原有 v-for 数据行
 *   2. 存在无事件任务时空态文案含数量 N，且 N 与顶部提示条同源（tasks_without_events）
 *   3. 搜索无结果且无无事件任务时显示「无匹配」，与「确实没有事件/记录」区分
 *   4. zh/en 词条齐备，en 包无中文残留
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/Pipeline.vue'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/pipeline.json'), 'utf8')
);
const EN = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/pipeline.json'), 'utf8')
);

const CQ = /[\u4e00-\u9fff]/;

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('空态行接线：pagePipes 为空时渲染且跨 8 列', function () {
  assert.ok(/<tr v-if="pagePipes\.length === 0" class="pl__empty-row">/.test(VIEW), '缺空态行');
  assert.ok(/<td colspan="8">/.test(VIEW), '空态行应跨全部 8 列');
  assert.ok(/{{ emptyState\.title }}/.test(VIEW), '空态标题应绑定 emptyState');
  assert.ok(/v-if="emptyState\.hint"/.test(VIEW), '空态提示应有条件渲染');
});

check('原有表格数据行行为不变（回归）', function () {
  assert.ok(/v-for="p in pagePipes"/.test(VIEW), '数据行 v-for 不应被移除');
  assert.ok(/@click="selPipe\(allPipes\.indexOf\(p\)\)"/.test(VIEW), '行选中不应被改动');
  assert.ok(/@dblclick="rowDblClick\(allPipes\.indexOf\(p\)\)"/.test(VIEW), '双击不应被改动');
});

check('数量 N 与顶部提示条同源', function () {
  assert.ok(/const tweTotal = computed/.test(VIEW), '缺 tweTotal');
  assert.ok(/props\.data\.tasks_without_events \|\| \[\]\)\.length/.test(VIEW), 'N 应取 tasks_without_events');
  const twe = VIEW.slice(VIEW.indexOf('const tweShown'), VIEW.indexOf('const tweMore'));
  assert.ok(/props\.data\.tasks_without_events/.test(twe), '顶部提示条应同样取自 tasks_without_events');
  assert.ok(
    /t\('pipeline\.empty_no_events_hint', \{ count: tweTotal\.value \}\)/.test(VIEW),
    '空态 N 应使用 tweTotal'
  );
});

check('三态判定：无事件 / 无匹配 / 通用空态', function () {
  assert.ok(/const hasTasksWithoutEvents = computed/.test(VIEW), '缺 hasTasksWithoutEvents');
  assert.ok(/props\.data\.has_tasks_without_events/.test(VIEW), '应兼容服务端布尔标记');
  assert.ok(/const hasAppliedQuery = computed/.test(VIEW), '缺 hasAppliedQuery');
  assert.ok(/pipeline\.empty_no_events_title/.test(VIEW), '缺无事件空态标题');
  assert.ok(/pipeline\.empty_no_match_title/.test(VIEW), '缺无匹配空态标题');
  assert.ok(/pipeline\.empty_no_match_hint/.test(VIEW), '缺无匹配空态提示');
  assert.ok(/pipeline\.empty_no_records_title/.test(VIEW), '缺通用空态标题');
});

check('空态样式：居中且不触发行 hover/pointer', function () {
  assert.ok(/\.pl__empty-row \{\s*cursor: default;/.test(VIEW), '空态行应禁用 pointer');
  assert.ok(/\.pl__empty-row:hover td \{\s*background: transparent;/.test(VIEW), '空态行 hover 应保持透明');
  assert.ok(/\.pl__empty \{[^}]*text-align: center;/.test(VIEW), '空态应居中');
});

check('zh/en 词条齐备且 en 无中文', function () {
  const keys = [
    'empty_no_events_title',
    'empty_no_events_hint',
    'empty_no_match_title',
    'empty_no_match_hint',
    'empty_no_records_title',
  ];
  keys.forEach(function (k) {
    assert.ok(ZH[k], 'zh 缺 ' + k);
    assert.ok(EN[k], 'en 缺 ' + k);
    assert.ok(!CQ.test(EN[k]), 'en 包含中文: ' + k);
  });
  assert.ok(/\{\{count\}\}/.test(ZH.empty_no_events_hint), 'zh 数量占位缺失');
  assert.ok(/\{\{count\}\}/.test(EN.empty_no_events_hint), 'en 数量占位缺失');
});

check('新增空态块零硬编码中文', function () {
  const tpl = VIEW.slice(VIEW.indexOf('pl__empty-row'), VIEW.indexOf('</tbody>'));
  assert.ok(!CQ.test(tpl), '空态模板不应硬编码中文');
});

console.log('\n#4236 全部通过 (' + passed + '/7)');