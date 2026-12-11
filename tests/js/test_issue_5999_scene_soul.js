/*
 * Issue #5999 / #6525 — 场景编辑器 Soul：入口收敛进技能选择弹窗。
 *
 * Seam（用户可见行为）：
 *   技能选择弹窗列表新增「自定义 Soul」选项，点选后内容区原地变为可纵向拖高的
 *   textarea（i18n placeholder、实时 x/20000 计数、超长置红、阻止保存）；确定写
 *   node.soul 并清空 skill/skill_id，空文本等同解绑，取消不落改动；节点卡不再有
 *   独立 Soul 面板（无三态切换），保留「Soul」徽标且点徽标直达 Soul 编辑态；
 *   选技能清 Soul（UI 单选）；保存/草稿链路继续携带 soul 与 soul_name。
 */
const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const FE = path.resolve(__dirname, '../../src/api/frontend');
const read = (p) => fs.readFileSync(path.join(FE, p), 'utf8');
const DASH = read('app/src/views/DashboardView.vue');
const DASH_TPL = DASH.slice(0, DASH.indexOf('<script'));
const zhDash = JSON.parse(read('shell/locales/zh/dashboard.json'));
const enDash = JSON.parse(read('shell/locales/en/dashboard.json'));

let passed = 0;
let total = 0;
function check(name, fn) {
  total++;
  fn();
  passed++;
  console.log('  ✓ ' + name);
}
function fnSeg(name, len) {
  const i = DASH.indexOf('function ' + name + '(');
  assert.ok(i >= 0, '应存在 ' + name);
  return DASH.slice(i, i + (len || 1200));
}

check('技能弹窗新增「自定义 Soul」选项，点选原地切换内容区', function () {
  assert.ok(/skm-row--soul/.test(DASH_TPL), '列表应有自定义 Soul 选项行');
  assert.ok(/@click="enterSoulMode\(\)"/.test(DASH_TPL), '点选项应进入 Soul 模式');
  assert.ok(/skillPanel\.mode === 'soul'/.test(DASH_TPL), '弹窗应支持 Soul 模式');
  assert.ok(/skillPanel\.mode === 'skills'/.test(DASH_TPL), '技能列表与 Soul 编辑区互斥');
  const enter = fnSeg('enterSoulMode', 200);
  assert.ok(/skillPanel\.mode = 'soul'/.test(enter), 'enterSoulMode 应切换模式');
});

check('节点卡删除独立 Soul 面板与三态切换', function () {
  assert.ok(!/ap-nd-soulbox/.test(DASH), '节点卡不应再有 ap-nd-soulbox');
  assert.ok(!/ap-nd-soulmode/.test(DASH), '不应再三态切换按钮');
  assert.ok(!/setSoulMode|inferSoulMode|effectiveSkill|effectiveSoul|soulMode/.test(DASH),
    '不应保留三态切换及模式分叉函数');
});

check('Soul 编辑区：textarea + i18n placeholder + x/20000 计数 + 超长置红', function () {
  assert.ok(/v-model="skillPanel\.soulDraft"/.test(DASH_TPL), '应绑定草稿文本');
  assert.ok(/soul_placeholder/.test(DASH_TPL), 'placeholder 应走 i18n');
  assert.ok(/resize: vertical/.test(DASH), 'textarea 应可纵向拖高');
  assert.ok(/skillPanel\.soulDraft\.length[\s\S]{0,120}SOUL_MAX_LEN/.test(DASH_TPL),
    '应有 x / 20000 计数');
  assert.ok(/dbv-soul-error/.test(DASH_TPL) && /soul_too_long/.test(DASH_TPL),
    '超长应置红提示');
});

check('确定写 node.soul 并清 skill/skill_id；超长阻止保存；空文本等同解绑', function () {
  const confirm = fnSeg('confirmSoulPick', 1400);
  assert.ok(/\.trim\(\)/.test(confirm), '确定应 trim');
  assert.ok(/node\.soul = text/.test(confirm), '应写 node.soul');
  assert.ok(/node\.skill = ''/.test(confirm), '应清空 skill');
  assert.ok(/node\.skill_id = 0/.test(confirm), '应清空 skill_id');
  assert.ok(/text\.length > SOUL_MAX_LEN/.test(confirm), '超长应阻止保存');
  assert.ok(/return/.test(confirm), '超长应提前返回');
});

check('取消不落改动；重开 Soul 编辑态并回显原文', function () {
  const open = fnSeg('openSkillModal', 700);
  assert.ok(/skillPanel\.soulDraft = node \? String\(node\.soul \|\| ''\) : ''/.test(open),
    '打开时应把已有 soul 预填到草稿');
  assert.ok(/initialMode === 'soul'/.test(open), '应支持直达 Soul 编辑态');
  assert.ok(/!initialMode && _soulOnly/.test(open), 'soul-only 节点默认入口重开应落 Soul 编辑态');
  const close = fnSeg('closeSkillModal', 200);
  assert.ok(!/node\.soul\s*=/.test(close), '取消不应写 node.soul');
});

check('Soul 徽标保留且点击直达 Soul 编辑态', function () {
  assert.ok(/dbv-soul-badge/.test(DASH_TPL), '节点卡应显示 Soul 徽标');
  assert.ok(/openSoulModal\(node\.id\)/.test(DASH_TPL), '点徽标应直达 Soul 编辑态');
  const soul = fnSeg('openSoulModal', 250);
  assert.ok(/openSkillModal\(agentType, 'soul'\)/.test(soul), '徽标入口应强制 Soul 模式');
  const active = fnSeg('nodeSoulActive', 300);
  assert.ok(/soulText\(node\)/.test(active), '徽标按 node.soul 判定');
  const title = fnSeg('nodeSoulTitle', 500);
  assert.ok(/split\(\/\\r\?\\n\/\)/.test(title) && /t\('soul_mode_soul'\)/.test(title),
    'tooltip 取首行并按 locale 回落默认文案');
});

check('UI 单选：选技能清 Soul；配置判定按 skill/soul 直读', function () {
  const pick = fnSeg('pickSkill', 1400);
  assert.ok(/node\.soul = ''/.test(pick), '选技能应清空 Soul');
  const conf = fnSeg('nodeConfigured', 300);
  assert.ok(/node\.skill/.test(conf) && /soulText\(node\)/.test(conf), 'skill 与 soul 至少其一');
});

check('保存负载/草稿/编辑节点全链携带 soul 与 soul_name', function () {
  const payload = fnSeg('buildNodesPayload', 900);
  assert.ok(/soul: soulText\(n\)/.test(payload), '负载应带 soul');
  assert.ok(/soul_name:/.test(payload), '负载应带 soul_name');
  const ser = fnSeg('serializeNodes', 900);
  assert.ok(/soul: n\.soul \|\| ''/.test(ser) && /soul_name: n\.soul_name/.test(ser),
    '草稿不得丢 soul/soul_name');
  const apply = fnSeg('applyDraftNodes', 1100);
  assert.ok(/en\.soul = dn\.soul/.test(apply), '草稿恢复应回填 soul');
  const build = fnSeg('buildEditNodes', 1900);
  assert.ok(/soul: node\.soul/.test(build), '编辑态应继承 soul');
  assert.ok(!/soulMode/.test(build), '编辑态不应再回显模式');
});

check('<script setup> 抽取后为合法 ES 模块（SFC 语法校验）', function () {
  const start = DASH.indexOf('<script setup>');
  assert.ok(start >= 0, '应存在 <script setup>');
  const body = DASH.slice(start + '<script setup>'.length, DASH.indexOf('</script>'));
  const tmp = path.join(os.tmpdir(), 'dash-5999-' + process.pid + '.mjs');
  fs.writeFileSync(tmp, body);
  try {
    execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' });
  } finally {
    fs.unlinkSync(tmp);
  }
});

check('i18n：新增/调整词条进入 zh/en 双包', function () {
  ;['soul_mode_soul', 'soul_option_desc', 'soul_edit_hint', 'soul_placeholder',
    'soul_too_long', 'skill_or_soul_empty_warning'].forEach(function (k) {
    assert.ok(zhDash[k], 'zh dashboard.json 缺 ' + k);
    assert.ok(enDash[k], 'en dashboard.json 缺 ' + k);
  });
});

console.log('\n#5999/#6525 场景节点 Soul 前端契约通过 (' + passed + '/' + total + ')');
