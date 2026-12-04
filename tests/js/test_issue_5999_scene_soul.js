/*
 * Issue #5999 — 场景编辑器 Soul：三模式切换、编辑与字数校验、徽标/回显。
 *
 * Seam（用户可见行为）：
 *   节点卡支持「技能 / 自定义 Soul / 两者」；Soul 编辑区等宽 textarea、实时
 *   字数 x/20000、可折叠预览、保存前 trim、空 Soul 禁止保存；节点卡显示 Soul
 *   徽标；未选技能节点显示「自定义 Soul」；复制/模板场景 soul 回显不丢换行中文。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const FE = path.resolve(__dirname, '../../src/api/frontend');
const read = (p) => fs.readFileSync(path.join(FE, p), 'utf8');
const DASH = read('app/src/views/DashboardView.vue');
const DASH_TPL = DASH.slice(0, DASH.indexOf('<script'));
const zhDash = JSON.parse(read('shell/locales/zh/dashboard.json'));
const enDash = JSON.parse(read('shell/locales/en/dashboard.json'));

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}
function fnSeg(name, len) {
  const i = DASH.indexOf('function ' + name + '(');
  assert.ok(i >= 0, '应存在 ' + name);
  return DASH.slice(i, i + (len || 1200));
}

check('节点卡提供三模式切换（技能/自定义 Soul/两者）', function () {
  assert.ok(/setSoulMode\(node, 'skill'\)/.test(DASH_TPL), '缺少技能模式');
  assert.ok(/setSoulMode\(node, 'soul'\)/.test(DASH_TPL), '缺少 Soul 模式');
  assert.ok(/setSoulMode\(node, 'both'\)/.test(DASH_TPL), '缺少两者模式');
});

check('Soul 编辑区：textarea + 字数计数 + 折叠预览 + 徽标', function () {
  assert.ok(/dbv-soul-input/.test(DASH_TPL), '应有等宽 Soul textarea');
  assert.ok(/soulLen\(node\)[\s\S]{0,80}SOUL_MAX_LEN/.test(DASH_TPL), '应有 x / 20000 字数');
  assert.ok(/dbv-soul-preview/.test(DASH_TPL) && /<details/.test(DASH_TPL), '预览应可折叠');
  assert.ok(/dbv-soul-badge/.test(DASH_TPL), '节点卡应显示 Soul 徽标');
});

check('配置判定：skill 与 soul 至少其一，模式生效字段隔离', function () {
  const effS = fnSeg('effectiveSkill', 500);
  const effO = fnSeg('effectiveSoul', 500);
  const conf = fnSeg('nodeConfigured', 300);
  assert.ok(/mode === 'soul' \? ''/.test(effS), 'Soul 模式应忽略 skill');
  assert.ok(/mode === 'skill' \? ''/.test(effO), '技能模式应忽略 soul');
  assert.ok(/effectiveSkill\(node\)[\s\S]*effectiveSoul\(node\)/.test(conf), '二选一配置判定');
});

check('保存前 trim + 空配置/超长拦截', function () {
  const v = fnSeg('validateSoulNodes', 1800);
  assert.ok(/\.trim\(\)/.test(v), '保存前应 trim');
  assert.ok(/soulLen\(n\) > SOUL_MAX_LEN/.test(v), '应拦截超长 Soul');
  assert.ok(/skill_or_soul_empty_warning/.test(v), '应拦截双空节点');
  const c = fnSeg('saveCreateScene', 500);
  const e = fnSeg('saveSceneEdit', 400);
  assert.ok(/validateSoulNodes\(editNodes\.value\)/.test(c), '创建保存应校验 Soul');
  assert.ok(/validateSoulNodes\(editNodes\.value\)/.test(e), '编辑保存应校验 Soul');
});

check('保存负载/草稿/编辑节点/回显全链携带 soul 与 soul_name', function () {
  const payload = fnSeg('buildNodesPayload', 900);
  assert.ok(/soul: effectiveSoul\(n\)/.test(payload), '负载应带 soul');
  assert.ok(/soul_name:/.test(payload), '负载应带 soul_name');
  const ser = fnSeg('serializeNodes', 900);
  assert.ok(/soul: n\.soul/.test(ser) && /soul_name: n\.soul_name/.test(ser), '草稿不得丢 soul');
  const apply = fnSeg('applyDraftNodes', 1100);
  assert.ok(/en\.soul = dn\.soul/.test(apply), '草稿恢复应回填 soul');
  const build = fnSeg('buildEditNodes', 1900);
  assert.ok(/soul: node\.soul/.test(build), '编辑态应继承 soul');
  assert.ok(/soulMode: node\.soulMode \|\| inferSoulMode\(node\)/.test(build), '编辑态应回显模式');
});

check('场景列表/节点显示「自定义 Soul」而非空白', function () {
  const seg = fnSeg('nodeSkill', 800);
  assert.ok(/node\.soul/.test(seg), 'nodeSkill 应识别 soul');
  assert.ok(/自定义 Soul/.test(seg), '缺省展示自定义 Soul');
  const title = fnSeg('nodeSoulTitle', 300);
  assert.ok(/soul_name/.test(title) && /自定义 Soul/.test(title), 'Soul 标题回落');
});

check('复制/模板场景回显保留换行与中文（草稿 JSON 序列化）', function () {
  const ser = fnSeg('serializeNodes', 900);
  assert.ok(/soul: n\.soul \|\| ''/.test(ser), 'soul 原样透传，不转义/截断');
});

check('i18n：Soul 词条进入 zh/en 双包', function () {
  ;['soul_mode_skill', 'soul_mode_soul', 'soul_mode_both', 'soul_placeholder',
    'soul_preview', 'soul_too_long', 'skill_or_soul_empty_warning'].forEach(function (k) {
    assert.ok(zhDash[k], 'zh dashboard.json 缺 ' + k);
    assert.ok(enDash[k], 'en dashboard.json 缺 ' + k);
  });
});

console.log('\n#5999 场景节点 Soul 前端契约通过 (' + passed + '/8)');
