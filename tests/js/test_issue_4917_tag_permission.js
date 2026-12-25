/*
 * Issue #4917 — 引擎角色标签「无修改权限置灰」前端行为回归。
 *
 * 行为：
 *   1) canEditTags(rt) 只认服务端 can_edit_tags === true，字段缺失/非布尔按无权限；
 *   2) edTagDisabled(tg) 在无权限时对所有角色返回 true（置灰）；
 *   3) 有权限时保持原场景过滤口径（场景外的非豁免角色仍不可勾）；
 *   4) saveEngineTags 入口在无权限时直接返回，不发 PUT /tags；
 *   5) 保存按钮 / label 容器禁用态与提示词条双包同步。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '../..');
const VUE = fs.readFileSync(
  path.join(REPO, 'src/api/frontend/app/src/views/RuntimesView.vue'),
  'utf8',
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(REPO, 'src/api/frontend/shell/locales/zh/runtimes.json'), 'utf8'),
);
const EN = JSON.parse(
  fs.readFileSync(path.join(REPO, 'src/api/frontend/shell/locales/en/runtimes.json'), 'utf8'),
);

function fnText(name) {
  const i = VUE.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0;
  let started = false;
  for (let j = i; j < VUE.length; j++) {
    if (VUE[j] === '{') {
      d++;
      started = true;
    } else if (VUE[j] === '}') {
      d--;
      if (started && d === 0) return VUE.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

const canEditTags = new Function('return (' + fnText('canEditTags') + ')')();

function makeEdTagDisabled(ctx) {
  return new Function(
    'engineDetail',
    'edSceneTags',
    'sceneAvailableRoles',
    'SCENE_FILTER_EXEMPT_TAGS',
    'canEditTags',
    fnText('edTagDisabled') + '\nreturn edTagDisabled;',
  )(ctx.engineDetail, ctx.edSceneTags, ctx.sceneAvailableRoles, ctx.exempt, canEditTags);
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('canEditTags 缺省按无权限（字段缺失/非 true 均 false）', function () {
  assert.strictEqual(canEditTags(undefined), false);
  assert.strictEqual(canEditTags(null), false);
  assert.strictEqual(canEditTags({}), false);
  assert.strictEqual(canEditTags({ can_edit_tags: false }), false);
  assert.strictEqual(canEditTags({ can_edit_tags: 'true' }), false);
  assert.strictEqual(canEditTags({ can_edit_tags: true }), true);
});

check('无权限：所有角色标签置灰（含场景豁免角色）', function () {
  const disabled = makeEdTagDisabled({
    engineDetail: { value: { can_edit_tags: false } },
    edSceneTags: { value: ['blog'] },
    sceneAvailableRoles: () => ['coding'],
    exempt: ['all'],
  });
  assert.strictEqual(disabled('all'), true);
  assert.strictEqual(disabled('coding'), true);
  assert.strictEqual(disabled('qa'), true);
});

check('有权限：保持原场景过滤口径（场景外非豁免角色不可勾）', function () {
  const ctx = {
    engineDetail: { value: { can_edit_tags: true } },
    edSceneTags: { value: ['blog'] },
    sceneAvailableRoles: () => ['coding'],
    exempt: ['all'],
  };
  const disabled = makeEdTagDisabled(ctx);
  assert.strictEqual(disabled('all'), false);
  assert.strictEqual(disabled('coding'), false);
  assert.strictEqual(disabled('qa'), true);
});

check('saveEngineTags 无权限入口拦截早于 API 调用', function () {
  const body = fnText('saveEngineTags');
  const guard = body.indexOf('if (!canEditTags(rt))');
  assert.ok(guard >= 0, 'saveEngineTags 必须有 canEditTags 守卫');
  assert.ok(guard < body.indexOf('API()'), '守卫必须在 API() 之前');
});

check('保存按钮/label 置灰与提示挂载 + i18n 双包', function () {
  assert.ok(/:disabled="!canEditTags\(engineDetail\)"/.test(VUE), '保存按钮需 disabled');
  assert.ok(/'rtv-ed-taglbl-disabled': !canEditTags\(engineDetail\)/.test(VUE), 'label 需禁用态');
  assert.ok(/:title="canEditTags\(engineDetail\) \? '' : t\('label\.tags_no_permission'\)"/.test(VUE),
    '提示需挂 label/按钮容器');
  assert.ok(ZH.label.tags_no_permission && EN.label.tags_no_permission, 'label 词条双包缺失');
  assert.ok(ZH.toast.tags_no_permission && EN.toast.tags_no_permission, 'toast 词条双包缺失');
});

console.log('\n#4917 角色标签权限置灰 全部通过 (' + passed + '/5)');