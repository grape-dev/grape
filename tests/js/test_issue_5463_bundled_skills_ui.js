/*
 * Issue #5463 — 捆绑技能展示（前端切片）
 *
 * Seam（用户可见行为）：
 * 1. PluginMarketView 详情抽屉新增「捆绑技能」分区：loadDetail 成功后按插件名
 *    调 GET /api/plugins/{name}/skills；分区含空态、安装/卸载联动提示，
 *    逐项展示 skill_name/display_name、agent_type 徽标、来源与 annotated 降级标注。
 * 2. SkillsView 技能卡仅在 source_plugin 非空时渲染「来自插件 X」角标。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const FE = path.resolve(__dirname, '../../src/api/frontend');
const read = (p) => fs.readFileSync(path.join(FE, p), 'utf8');
const MARKET = read('app/src/views/PluginMarketView.vue');
const MARKET_TPL = MARKET.slice(0, MARKET.indexOf('<script'));
const SKILLS = read('app/src/views/SkillsView.vue');
const SKILLS_TPL = SKILLS.slice(0, SKILLS.indexOf('<script'));

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('详情加载后拉取捆绑技能（/plugins/{name}/skills）', function () {
  assert.ok(/function loadBundledSkills\(/.test(MARKET), '应有 loadBundledSkills');
  assert.ok(/\/plugins\/'\s*\+\s*encodeURIComponent\(name\)\s*\+\s*'\/skills'/.test(MARKET)
            || /\/plugins\/" \+ encodeURIComponent\(name\) \+ "\/skills"/.test(MARKET),
            '应调用 GET /api/plugins/{name}/skills');
  const i = MARKET.indexOf('function loadDetail(');
  assert.ok(i >= 0, '应存在 loadDetail');
  const seg = MARKET.slice(i, MARKET.indexOf('function loadVersions(', i));
  assert.ok(/loadBundledSkills\(d\.name\)/.test(seg), 'loadDetail 成功后应按 detail.name 拉捆绑技能');
});

check('捆绑技能分区：标题/空态/联动提示/来源标注齐全', function () {
  assert.ok(/tp\('bundled_title'\)/.test(MARKET_TPL), '分区标题走 tp(bundled_title)');
  assert.ok(/tp\('bundled_empty'\)/.test(MARKET_TPL), '空态文案 tp(bundled_empty)');
  assert.ok(/tp\('bundled_hint'\)/.test(MARKET_TPL), '分区应有安装自动创建/卸载联动移除提示');
  assert.ok(/bundledSkills/.test(MARKET_TPL), '分区应渲染 bundledSkills 列表');
  assert.ok(/source_plugin/.test(MARKET_TPL), '应渲染来源标注');
  assert.ok(/annotated/.test(MARKET_TPL), 'annotated=false 时应降级展示标注');
  assert.ok(/agent_type/.test(MARKET_TPL), '应渲染 agent_type 徽标');
});

check('SkillsView 普通技能卡按 source_plugin 渲染来源角标', function () {
  assert.ok(/s\.source_plugin/.test(SKILLS_TPL), '卡片应消费列表项 source_plugin');
  assert.ok(/tt\('from_plugin'/.test(SKILLS_TPL), '来源角标文案走 tt(from_plugin)');
  const i = SKILLS_TPL.indexOf("from_plugin");
  const near = SKILLS_TPL.slice(Math.max(0, i - 200), i + 40);
  assert.ok(/v-if="s\.source_plugin"/.test(near), '仅 source_plugin 非空时渲染角标');
});

check('i18n 兜底：两个视图的 KEY_DEFAULTS 均登记新文案', function () {
  assert.ok(/bundled_title:\s*'/.test(MARKET), 'PluginMarketView KEY_DEFAULTS 缺 bundled_title');
  assert.ok(/from_plugin:\s*'/.test(SKILLS), 'SkillsView KEY_DEFAULTS 缺 from_plugin');
});

check('tp 兜底串与 I18N.t 同口径替换 {{param}}', function () {
  const i = MARKET.indexOf('function tp(');
  assert.ok(i >= 0, '应存在 tp');
  const seg = MARKET.slice(i, MARKET.indexOf('const KEY_DEFAULTS', i));
  assert.ok(seg.indexOf("split('{{' + k + '}}')") >= 0,
            '缺语言包时兜底串也须把 {{name}} 替换成实参（否则回显字面占位符）');
});

console.log('\n#5463 捆绑技能前端契约通过 (' + passed + '/5)');
