/*
 * 组织仓库清单（Issue #5231）：未托管/被其它组织占用的仓库必须「列出但不可勾选」。
 *
 * 需求（PR #2719 复审 Required）：
 *   - hosted === false（未托管）→ 复选框 disabled，并渲染可执行提示；
 *   - hosted=true 但 bindable=false（已归属其它组织 / 当前账号无仓库权限）也不可勾选，
 *     否则提交必然 409 conflict；
 *   - 清单顶层 inventory.reason（权限不足/同步失败/空命名空间）必须渲染成 banner，
 *     空列表也要带原因，不能退化成无原因空列表；
 *   - shell（js/pages/org_pipeline.js）与 Vue（views/Organizations.vue）两处 picker 同口径。
 *
 * 这是源级回归断言：CI 的 lint workflow 已登记本套件，删掉任一条即红。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/js/pages/org_pipeline.js'), 'utf8');
const VUE = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/Organizations.vue'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/organizations.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/organizations.json'), 'utf8'));

function funcBody(source, name) {
  const start = source.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '缺少函数 ' + name);
  const rest = source.slice(start);
  const next = rest.search(/\n(?:function |watch\(|onMounted|onUnmounted|let |const )/);
  return next >= 0 ? rest.slice(0, next) : rest;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('shell：未托管 / 不可关联仓库不可勾选，且仍留在清单里', function () {
  const render = funcBody(SHELL, '_orgRepoPickerRender');
  assert.ok(/var unhosted = \(r\.hosted === false\)/.test(render),
    'shell 必须识别 hosted === false');
  assert.ok(/var disabled = bound \|\| unhosted \|\| \(r\.bindable === false\)/.test(render),
    'bindable=false（已归属其它组织/无权限）也必须 disabled');
  assert.ok(/\(disabled \? 'disabled' : ''\)/.test(render),
    'checkbox 必须按 disabled 渲染 disabled 属性');
  const fetchBlock = SHELL.slice(SHELL.indexOf("API.get('/orgs/' + orgId + '/repos/available')"));
  assert.ok(/_orgRepoPickerState\.repos = \(d && d\.repos\) \|\| \[\]/.test(fetchBlock),
    '不得把未托管仓库从清单里过滤掉（用户反馈的核心是看不到全部仓库）');
});

check('shell：未托管提示与 inventory.reason banner 都渲染', function () {
  const render = funcBody(SHELL, '_orgRepoPickerRender');
  assert.ok(/var hintText = r\.reason \|\|/.test(render), '未托管项必须渲染 reason');
  assert.ok(/_orgpEsc\(hintText\)/.test(render), 'reason 必须经 _orgpEsc 转义后渲染');
  assert.ok(/_orgRepoPickerState\.inventory\.reason/.test(render),
    '空列表必须优先展示 inventory.reason');
  assert.ok(/_orgpEsc\(emptyText\)/.test(render), '空列表原因必须转义渲染');
  assert.ok(/picker_unhosted/.test(render) && /picker_hosted_other_org/.test(render),
    'shell 缺少未托管/已归属其它组织徽标');
  const banner = funcBody(SHELL, '_orgRepoPickerBanner');
  assert.ok(/inv\.reason/.test(banner), 'banner 必须渲染 inventory.reason');
  assert.ok(/picker_inventory_count/.test(banner), 'banner 必须展示组织可见/可勾选/未托管计数');
  assert.ok(/inv\.pending \|\| inv\.syncing/.test(banner), '同步中状态必须有提示');
});

check('Vue：hosted===false / bindable===false 都禁用，并保留未托管行', function () {
  assert.ok(/:disabled="isBindRepoDisabled\(r\)"/.test(VUE),
    'Vue picker checkbox 必须绑定 isBindRepoDisabled');
  const body = funcBody(VUE, 'isBindRepoDisabled');
  assert.ok(/row\.hosted === false/.test(body), '未托管必须 disabled');
  assert.ok(/row\.bindable === false/.test(body),
    'bindable=false（已归属其它组织/无权限）必须 disabled');
  assert.ok(/rows\.filter\(\s*\(r\) => !r\.bound_here && !r\.is_org_repo\s*\)/.test(VUE),
    'Vue 只过滤已关联/组织仓库，未托管仓库必须保留');
});

check('Vue：组织级原因 banner 与空列表原因', function () {
  assert.ok(/v-if="bindRepoInventoryBanner\(\)"/.test(VUE), 'Vue 缺少组织级 banner');
  const banner = funcBody(VUE, 'bindRepoInventoryBanner');
  assert.ok(/inv\.reason/.test(banner), 'banner 必须渲染 inventory.reason');
  assert.ok(/picker_inventory_count/.test(banner), 'banner 必须展示计数');
  assert.ok(/inv\.pending \|\| inv\.syncing/.test(banner), '同步中状态必须有提示');
  assert.ok(/bindRepoInventory\.reason \|\|\s*ct\('organizations\.workbench\.repos\.picker_empty'\)/.test(VUE),
    'Vue 空列表必须优先展示 inventory.reason');
  assert.ok(/v-if="r\.reason \|\| !r\.hosted"/.test(VUE),
    'Vue 未托管/被其它组织占用的行必须渲染原因');
});

check('zh/en 文案齐全（未托管 + 已归属其它组织 + 计数/同步态）', function () {
  for (const [label, dict] of [['zh', ZH], ['en', EN]]) {
    const reps = dict.workbench.repos;
    for (const key of ['picker_unhosted', 'picker_unhosted_hint',
                       'picker_hosted_other_org', 'picker_inventory_count',
                       'picker_inventory_syncing', 'picker_inventory_status']) {
      assert.ok(typeof reps[key] === 'string' && reps[key].length,
        label + ' 缺少 i18n key organizations.workbench.repos.' + key);
    }
  }
});

console.log('\n' + passed + ' checks passed');