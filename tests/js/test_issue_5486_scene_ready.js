/*
 * Issue #5486 — 未就绪组织场景在新建需求弹窗置灰不可选 + 替代路径提示可渲染。
 *
 * 后端 /scenes/with-pipeline 对组织场景输出 ready=false + missing_skills；
 * 前端场景下拉消费 ready 并禁用未就绪项，同时把 hint 真正渲染到界面。
 *
 * 本测试不再只做源码 grep：
 *   1. 抽取 loadScenes 真实执行，用后端样例驱动，断言映射出的 scene 行带 ready/hint；
 *   2. 抽取场景 <option> / 选中提示 <div> 模板片段，按 Vue 绑定语义渲染，
 *      断言未就绪项的 title 与选中提示文案确实出现在渲染结果里。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const SRC_PATH = path.resolve(__dirname, '../../src/api/frontend/app/src/views/IssuesView.vue');
const src = fs.readFileSync(SRC_PATH, 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function fnBody(name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到函数 ' + name);
  let d = 0;
  let started = false;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

function anonFnAfter(marker) {
  const i = src.indexOf(marker);
  if (i < 0) throw new Error('未找到 ' + marker);
  const start = src.indexOf('{', i);
  let d = 0;
  for (let j = start; j < src.length; j++) {
    if (src[j] === '{') d++;
    else if (src[j] === '}') {
      d--;
      if (d === 0) return src.slice(src.indexOf('function', i), j + 1);
    }
  }
  throw new Error(marker + ' 括号不闭合');
}

// 用例文案改从 locales tasks.json 取（e80340ea 起 IssuesView 的未就绪文案已移出组件，
// 组件内自带「假文案」的兜底默认值已删，测试必须与 locales 单一事实源对齐）。
const LOCALES_ZH = JSON.parse(
  fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/shell/locales/zh/tasks.json'),
    'utf8',
  ),
);
function localeText(key) {
  const val = key.split('.').reduce(function (o, k) {
    return o == null ? o : o[k];
  }, LOCALES_ZH);
  if (typeof val !== 'string') throw new Error('缺少 locales 文案 ' + key);
  return val;
}
const NOT_READY_TAG = localeText('create.scene_not_ready_suffix');
const NOT_READY_HINT = localeText('create.scene_not_ready_hint');

// ── 极简 Vue 模板绑定求值（只覆盖本片段用到的 {{ }} 与 :attr）──
function evalExpr(expr, scope) {
  return new Function('s', 'selectedSceneHint', 'return (' + expr + ')')(scope.s, scope.selectedSceneHint);
}
function renderFragment(tpl, scope) {
  let out = tpl.replace(/\{\{\s*([\s\S]+?)\s*\}\}/g, function (_, expr) {
    const v = evalExpr(expr, scope);
    return v === undefined || v === null ? '' : String(v);
  });
  out = out.replace(/:([\w-]+)="([^"]*)"/g, function (_, name, expr) {
    const v = evalExpr(expr, scope);
    if (v === undefined || v === null || v === false) return '';
    return ' ' + name + '="' + String(v).replace(/"/g, '&quot;') + '"';
  });
  return out;
}

const OPTION_TPL = (src.match(/<option\s+v-for="s in modal\.scenes"[\s\S]*?<\/option>/) || [])[0];
const HINT_TPL = (src.match(/<div\s+v-if="selectedSceneHint"[\s\S]*?<\/div>/) || [])[0];

const FIXTURE = [
  { id: 'org-a', name: '组织A', scope: 'org', ready: false, missing_skills: ['skill-x'] },
  { id: 'repo-b', name: '仓库B', scope: 'repo', ready: true, missing_skills: [] },
  { id: 'org-c', name: '组织C', scope: 'org', missing_skills: ['skill-y'] },
];

;(async function main() {
  assert.ok(OPTION_TPL, '缺少场景 option 模板');
  assert.ok(HINT_TPL, '缺少选中场景提示模板');

  // 真实执行 loadScenes 映射逻辑（后端 ready=false 不得被前端吞掉）
  const modal = { scenes: [], sceneId: '', mode: 'create' };
  const API = function () {
    return {
      get: function () {
        return Promise.resolve({ scenes: FIXTURE });
      },
    };
  };
  const t = function (key) {
    if (key === 'create.scene_not_ready_suffix') return NOT_READY_TAG;
    if (key === 'create.scene_not_ready_hint') return NOT_READY_HINT;
    return key;
  };
  const loadScenes = new Function('modal', 'API', 't', 'td', 'updateSceneWarn', 'return ' + fnBody('loadScenes'))(
    modal,
    API,
    t,
    function (k) {
      return k;
    },
    function () {},
  );
  loadScenes('org/repo', false);
  await new Promise(function (r) {
    setTimeout(r, 0);
  });

  assert.strictEqual(modal.scenes.length, 3, '应映射全部场景');

  const notReady = modal.scenes.find(function (s) {
    return s.id === 'org-a';
  });
  const ready = modal.scenes.find(function (s) {
    return s.id === 'repo-b';
  });
  const missingFlag = modal.scenes.find(function (s) {
    return s.id === 'org-c';
  });

  check('loadScenes 将 ready=false 映射为不可选并携带 hint', function () {
    assert.strictEqual(notReady.ready, false, 'org-a 应不可选');
    assert.strictEqual(notReady.hint, NOT_READY_HINT, '未就绪项应携带替代路径 hint');
    assert.ok(notReady.label.indexOf(NOT_READY_TAG) >= 0, 'label 应带未就绪标注');
  });

  check('就绪场景不置灰、不携带 hint', function () {
    assert.strictEqual(ready.ready, true, 'repo-b 应可选');
    assert.strictEqual(ready.hint, '', '就绪项不应有提示');
  });

  check('缺省 ready 视为就绪（不误伤历史后端）', function () {
    assert.strictEqual(missingFlag.ready, true, 'ready 缺省不应置灰');
    assert.strictEqual(missingFlag.hint, '');
  });

  check('渲染 option：未就绪项输出 title 与 disabled，label 可见', function () {
    const html = renderFragment(OPTION_TPL, { s: notReady });
    assert.ok(html.indexOf('title="' + NOT_READY_HINT + '"') >= 0, 'option 渲染结果应含 hint title');
    assert.ok(/\bdisabled\b/.test(html), '未就绪 option 应 disabled');
    assert.ok(html.indexOf(NOT_READY_TAG) >= 0, 'option 文本应含未就绪标注');
  });

  check('渲染 option：就绪项无 title/disabled', function () {
    const html = renderFragment(OPTION_TPL, { s: ready });
    assert.ok(!/\btitle=/.test(html), '就绪项不应有 title');
    assert.ok(!/\bdisabled\b/.test(html), '就绪项不应 disabled');
  });

  check('选中未就绪场景时提示常驻渲染（不依赖悬停）', function () {
    modal.sceneId = 'org-a';
    const hintFn = new Function('modal', 'return (' + anonFnAfter('const selectedSceneHint = computed(') + ')')(modal);
    const hint = hintFn();
    assert.strictEqual(hint, NOT_READY_HINT, 'computed 应取到未就绪 hint');
    const html = renderFragment(HINT_TPL, { selectedSceneHint: hint });
    assert.ok(html.indexOf(NOT_READY_HINT) >= 0, '选中提示应渲染替代路径文案');
    assert.ok(html.indexOf('普通流水线') >= 0, '替代路径应指向普通流水线');
  });

  console.log('\n#5486 全部通过 (' + passed + '/6)');
})();