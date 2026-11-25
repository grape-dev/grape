/*
 * Issue #4237 — 个人组织（is_personal）上下文短路组织派发请求
 *
 * 运行：node tests/js/test_issue_4237_personal_org_dispatch_short_circuit.js
 *
 * 验证点：
 *   1. personalOrg 纯函数：buildPersonalOrgMap / isPersonalOrg 判定正确。
 *   2. loadDispatchDetails 在下发 /orgs/{id}/dispatches 之前按 is_personal 短路
 *      （个人组织不发请求、不依赖 400 兜底；团队组织照常请求）。
 *   3. 模板为个人组织渲染静态说明（dispatch.personal_hint），不再留空白区块。
 *   4. zh/en 均有 dispatch.personal_hint 文案；组件内默认文案存在；
 *      shell i18n 缓存版本已 bump（locales/tasks.json 新增键需失效旧缓存）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW_PATH = path.join(ROOT, 'src/api/frontend/app/src/views/IssuesView.vue');
const VIEW = fs.readFileSync(VIEW_PATH, 'utf8');
const LIB = require(path.join(ROOT, 'src/api/frontend/app/src/lib/personalOrg.js'));

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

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

// 1. 纯函数判定
check('buildPersonalOrgMap 只收集 is_personal 组织', function () {
  const map = LIB.buildPersonalOrgMap([
    { id: 1, is_personal: true },
    { id: '2', is_personal: 1 },
    { id: 3, is_personal: false },
    { id: 4 },
    null,
  ]);
  assert.deepStrictEqual(map, { '1': true, '2': true });
});

check('isPersonalOrg 按字符串 id 匹配且缺省不短路', function () {
  const map = { '10': true };
  assert.strictEqual(LIB.isPersonalOrg(10, map), true);
  assert.strictEqual(LIB.isPersonalOrg('10', map), true);
  assert.strictEqual(LIB.isPersonalOrg('11', map), false);
  assert.strictEqual(LIB.isPersonalOrg('', map), false);
  assert.strictEqual(LIB.isPersonalOrg(10, {}), false);
});

// 2. 短路顺序：is_personal 判定必须先于派发请求
check('loadDispatchDetails 先判个人组织再发派发请求', function () {
  const b = fnBody('loadDispatchDetails');
  const idxGuard = b.indexOf('isPersonalOrg(orgId, map)');
  const idxGet = b.indexOf("'/orgs/'");
  assert.ok(idxGuard > 0, '应有 isPersonalOrg 短路判定');
  assert.ok(idxGet > idxGuard, '派发列表请求必须位于短路判定之后');
  assert.ok(/dispatchPersonal\.value = true/.test(b), '个人组织应置 dispatchPersonal=true');
  assert.ok(/dispatchPersonal\.value = false/.test(b), '团队组织应置 dispatchPersonal=false');
});

check('IssuesView 引入 personalOrg 纯函数', function () {
  assert.ok(/import \{ buildPersonalOrgMap, isPersonalOrg \} from '\.\.\/lib\/personalOrg\.js'/.test(VIEW));
});

// 3. 模板静态说明
check('个人组织渲染静态说明而非空白区块', function () {
  const m = VIEW.match(/v-else-if="dispatchPersonal"[\s\S]{0,400}?t\('dispatch\.personal_hint'\)/);
  assert.ok(m, '模板应有 dispatchPersonal 分支渲染 dispatch.personal_hint');
  assert.ok(/const dispatchPersonal = ref\(false\)/.test(VIEW), '应声明 dispatchPersonal 状态');
});

// 4. 文案与缓存版本
check('zh/en 均有 dispatch.personal_hint', function () {
  const zh = JSON.parse(fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/tasks.json'), 'utf8'));
  const en = JSON.parse(fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/tasks.json'), 'utf8'));
  assert.ok(zh.dispatch && zh.dispatch.personal_hint, 'zh 缺 personal_hint');
  assert.ok(en.dispatch && en.dispatch.personal_hint, 'en 缺 personal_hint');
  assert.ok(/'dispatch\.personal_hint':/.test(VIEW), '组件 TASK_DEFAULTS 应有兜底文案');
});

check('i18n 缓存版本已 bump（新键可下发）', function () {
  const html = fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/index.html'), 'utf8');
  const m = html.match(/__I18N_CACHE_VER__='(\d+)'/);
  assert.ok(m, 'index.html 应有 __I18N_CACHE_VER__');
  assert.ok(Number(m[1]) >= 94, '缓存版本应 ≥94（基线 93 + 本次语言包改动），当前 ' + m[1]);
});

console.log('\n全部通过：' + passed + ' 项');
