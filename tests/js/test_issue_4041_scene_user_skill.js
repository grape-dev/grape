/*
 * Issue #4041 — 个人（user 档）技能前端风险提示（源码级断言）
 *
 * 覆盖：
 *   1. 技能弹窗 user 分组风险条 + 「个人技能·所有者」徽标；
 *   2. 选中个人技能落库前二次确认；
 *   3. zh/en i18n 嵌套 key 齐备（dv2.skill_user_*）；
 *   4. 节点级 is_user_skill 徽标渲染且编辑态透传。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'),
  'utf8'
);

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') {
      d++;
      started = true;
    } else if (VIEW[j] === '}') {
      d--;
      if (started && d === 0) return VIEW.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('user 分组渲染风险条', function () {
  assert.ok(/g\.key === 'user'/.test(VIEW), '应有 user 分组判断');
  assert.ok(/dv2\.skill_user_risk/.test(VIEW), '应渲染 skill_user_risk 风险条');
});

check('user 技能行显示「个人技能·所有者」徽标', function () {
  assert.ok(/s\.scope === 'user'/.test(VIEW), '应按 scope=user 显示徽标');
  assert.ok(/dv2\.skill_user_badge/.test(VIEW), '应渲染 skill_user_badge');
});

check('节点级 is_user_skill 徽标', function () {
  assert.ok(/node\.is_user_skill/.test(VIEW), '节点应消费 is_user_skill');
  assert.ok(/node\.skill_owner/.test(VIEW), '节点应展示 skill_owner');
});

check('场景卡「个人技能·所有者」徽标', function () {
  assert.ok(/detailUserSkillBadge/.test(VIEW), '场景卡应渲染个人技能徽标');
  assert.ok(/n\.is_user_skill/.test(VIEW), '应按节点 is_user_skill 汇聚所有者');
});

check('场景中心列表卡「个人技能·所有者」徽标', function () {
  assert.ok(/sceneUserSkillBadge\(s\)/.test(VIEW), 'scn-row 应渲染 sceneUserSkillBadge');
  const b = fnBody('sceneUserSkillBadge');
  assert.ok(/n\.is_user_skill/.test(b), '列表卡应按节点 is_user_skill 汇聚所有者');
  assert.ok(/dv2\.skill_user_badge/.test(b), '列表卡应使用统一徽标文案');
});

check('场景卡徽标不打断名称 v-if/v-else 链', function () {
  const badge = VIEW.indexOf('<span v-if="detailUserSkillBadge"');
  const name = VIEW.indexOf('<div v-if="!inlineEdit"');
  assert.ok(badge >= 0 && name > badge, '徽标应位于名称展示 v-if 之前，不得插在 v-if/v-else 之间');
});

check('选中个人技能二次确认', function () {
  const b = fnBody('confirmSkillPick');
  assert.ok(/scope === 'user'/.test(b), '应按 user scope 触发确认');
  assert.ok(/skillConfirm\.open = true/.test(b), '应打开二次确认弹窗');
  const c = fnBody('confirmPersonalSkill');
  assert.ok(/pickSkill\(/.test(c), '确认后才落库');
});

check('个人技能徽标字段在编辑/草稿中透传', function () {
  const s = fnBody('serializeNodes');
  assert.ok(/is_user_skill/.test(s), '草稿序列化应保留 is_user_skill');
  assert.ok(/skill_owner/.test(s), '草稿序列化应保留 skill_owner');
  assert.ok(/is_user_skill/.test(VIEW.slice(VIEW.indexOf('function buildEditNodes'))),
    'buildEditNodes 应透传 is_user_skill');
});

['zh', 'en'].forEach(function (lang) {
  check(lang + ' 语言包含 user 档嵌套 key', function () {
    const data = JSON.parse(
      fs.readFileSync(
        path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'dashboard.json'),
        'utf8'
      )
    );
    ['skill_user_risk', 'skill_user_badge', 'skill_user_confirm_title',
      'skill_user_confirm_hint'].forEach(function (k) {
      assert.ok(
        data.dv2 && typeof data.dv2[k] === 'string' && data.dv2[k].length > 0,
        lang + ' 缺少 dv2.' + k
      );
    });
  });
});

console.log('\n#4041 全部通过 (' + passed + '/' + (8 + 2) + ')');