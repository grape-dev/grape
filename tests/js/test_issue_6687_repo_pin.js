/*
 * Issue #6687 — 仓库切换下拉「置顶」区与项内置顶/取消（行为级回归）。
 *
 * 需求：下拉顶部独立「置顶」区，跨组织跨平台、按 favorite_at 倒序；置顶项与分组区互斥；
 * 项内 ★/☆ 一键置顶/取消且不切仓；数量上限（10）前端拦截不写入。
 *
 * 运行：node tests/js/test_issue_6687_repo_pin.js
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');
const APP = fs.readFileSync(path.join(SHELL, 'js/app.js'), 'utf8');
const HTML = fs.readFileSync(path.join(SHELL, 'index.html'), 'utf8');

function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'app.js 缺少 ' + name);
  const open = src.indexOf('{', start);
  let depth = 0;
  for (let j = open; j < src.length; j++) {
    const ch = src[j];
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) return src.slice(start, j + 1);
    }
  }
  throw new Error('unbalanced ' + name);
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

const partition = new Function('return (' + extractFn(APP, '_partitionSidebarPinned') + ')')();

function repo(key, extra) {
  return Object.assign({ repo_key: key, full_name: key.split(':').pop(), is_favorite: false, favorite_at: '' }, extra || {});
}

check('置顶项独立成区并按 favorite_at 倒序，跨平台混杂在顶部', function () {
  const repos = [
    repo('gitcode:me/a'),
    repo('github:me/b', { is_favorite: true, favorite_at: '2026-12-01 10:00:00' }),
    repo('gitee:me/c', { is_favorite: true, favorite_at: '2026-12-03 10:00:00' }),
    repo('gitcode:me/d', { is_favorite: true, favorite_at: '2026-12-02 10:00:00' }),
  ];
  const got = partition(repos);
  assert.deepStrictEqual(got.pinned.map((r) => r.repo_key),
    ['gitee:me/c', 'gitcode:me/d', 'github:me/b'], '置顶区跨平台、按置顶时间倒序');
  assert.deepStrictEqual(got.grouped.map((r) => r.repo_key), ['gitcode:me/a'], '非收藏项留在分组区');
});

check('置顶区与分组区互斥：同一仓库只出现一次', function () {
  const repos = [
    repo('gitcode:me/a', { is_favorite: true, favorite_at: '2026-12-01 10:00:00' }),
    repo('github:me/b', { is_favorite: true, favorite_at: '2026-12-02 10:00:00' }),
    repo('gitcode:me/c'),
    repo('gitee:me/d'),
  ];
  const got = partition(repos);
  const keys = got.pinned.concat(got.grouped).map((r) => r.repo_key);
  assert.strictEqual(keys.length, repos.length);
  assert.strictEqual(new Set(keys).size, repos.length, '置顶项不得同时留在分组区');
});

check('取消置顶后回到分组区，且无重复、非收藏项相对顺序不变', function () {
  const repos = [
    repo('gitcode:me/a', { is_favorite: true, favorite_at: '2026-12-01 10:00:00' }),
    repo('gitcode:me/b'),
    repo('gitcode:me/c'),
  ];
  let got = partition(repos);
  assert.deepStrictEqual(got.pinned.map((r) => r.repo_key), ['gitcode:me/a']);
  repos[0].is_favorite = false;
  repos[0].favorite_at = '';
  got = partition(repos);
  assert.deepStrictEqual(got.pinned, [], '取消后置顶区为空');
  assert.deepStrictEqual(got.grouped.map((r) => r.repo_key), ['gitcode:me/a', 'gitcode:me/b', 'gitcode:me/c'],
    '取消后恢复原分组顺序且无重复');
});

check('置顶上限常量 = 10', function () {
  assert.ok(/var _REPO_PIN_LIMIT = 10;/.test(APP), '置顶上限常量为 10');
});

function loadToggle(favCount) {
  const all = [];
  for (let i = 0; i < favCount; i++) {
    all.push(repo('gitcode:me/f' + i, { is_favorite: true, favorite_at: '2026-12-0' + (i + 1) + ' 10:00:00' }));
  }
  all.push(repo('gitcode:me/new'));
  const calls = [];
  const toasts = [];
  const API = {
    put: (u) => { calls.push(['put', u]); return Promise.resolve({ is_favorite: true, favorite_at: '2026-12-09 10:00:00' }); },
    del: (u) => { calls.push(['del', u]); return Promise.resolve({ is_favorite: false, favorite_at: '' }); },
  };
  const fn = new Function('_sidebarReposAll', '_REPO_PIN_LIMIT', 'showToast', 'I18N', 'API',
    'encodeURIComponent', 'errMsg', '_paintSidebarRepoOptions',
    extractFn(APP, 'toggleRepoPin') + '\nreturn toggleRepoPin;')(
    all, 10, (m) => toasts.push(m), { t: (k) => k }, API, encodeURIComponent,
    (e) => String(e && e.message || e || ''), () => {});
  return { fn, all, calls, toasts };
}

(async function main() {
  {
    const ctx = loadToggle(10);
    ctx.fn('gitcode:me/new', null);
    assert.deepStrictEqual(ctx.calls, [], '已达上限不发起置顶请求');
    assert.ok(ctx.toasts.length === 1 && /pin_limit/.test(ctx.toasts[0]), '达到上限给出提示');
    assert.strictEqual(ctx.all.find((r) => r.repo_key === 'gitcode:me/new').is_favorite, false, '上限时不写入本地状态');
    passed++;
    console.log('  ✓ 上限 10 拦截置顶请求并提示，不写入');
  }

  {
    const ctx = loadToggle(2);
    ctx.fn('gitcode:me/new', null);
    assert.deepStrictEqual(ctx.calls, [['put', '/repos/favorite?repo_key=gitcode%3Ame%2Fnew']], '未达上限发起 PUT');
    await new Promise((r) => setTimeout(r, 0));
    const item = ctx.all.find((r) => r.repo_key === 'gitcode:me/new');
    assert.strictEqual(item.is_favorite, true, '成功后同步本地收藏状态');
    assert.ok(item.favorite_at, '成功后写入 favorite_at');
    passed++;
    console.log('  ✓ 未达上限 PUT 置顶并同步本地状态');
  }

  {
    const ctx = loadToggle(1);
    ctx.all[0].is_favorite = true;
    ctx.fn('gitcode:me/f0', null);
    assert.deepStrictEqual(ctx.calls, [['del', '/repos/favorite?repo_key=gitcode%3Ame%2Ff0']], '已置顶项发起 DELETE');
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(ctx.all[0].is_favorite, false, '取消后同步本地状态');
    passed++;
    console.log('  ✓ 已置顶项 DELETE 取消并同步本地状态');
  }

  check('渲染接线：先过滤/作用域后分区，置顶区在组织/平台分组之前', function () {
    const paint = extractFn(APP, '_paintSidebarRepoOptions');
    assert.ok(/_scopeSidebarRepos\(repos, _orgState\)/.test(paint), '先经组织作用域求可见集合');
    assert.ok(/_partitionSidebarPinned\(repos\)/.test(paint), '在过滤后分区');
    const pinIdx = paint.indexOf('app.repo.pinned_group');
    const orgIdx = paint.indexOf('app.repo.org_group');
    const platIdx = paint.indexOf('platformLabelOf(p)');
    assert.ok(pinIdx > 0 && pinIdx < orgIdx, '置顶区在组织仓库分组之前');
    assert.ok(pinIdx < platIdx, '置顶区在平台分组之前');
    assert.ok(/grouped\.forEach/.test(paint), '组织/平台分组只遍历非置顶项（互斥）');
  });

  check('选择弹层项内置顶按钮阻断冒泡，不触发切仓', function () {
    const render = extractFn(APP, '_renderRepoPickerList');
    assert.ok(/app\.toggleRepoPin\(this\.dataset\.rk, event\)/.test(render), '项内调用 toggleRepoPin');
    assert.ok(/sb-repoopt-pin/.test(render), '置顶按钮类名');
    assert.ok(/aria-pressed=/.test(render), '置顶按钮带 aria-pressed 状态');
    const toggle = extractFn(APP, 'toggleRepoPin');
    assert.ok(/ev\.stopPropagation\(\)/.test(toggle), 'toggleRepoPin 阻断冒泡');
    assert.ok(/API\.put\(url\)/.test(toggle) && /API\.del\(url\)/.test(toggle), '复用既有 PUT/DELETE /repos/favorite');
    assert.ok(/toggleRepoProvider, toggleRepoPin/.test(APP), 'app 对象暴露 toggleRepoPin');
  });

  check('中英文词条齐备', function () {
    const zh = JSON.parse(fs.readFileSync(path.join(SHELL, 'locales/zh/app.json'), 'utf8'));
    const en = JSON.parse(fs.readFileSync(path.join(SHELL, 'locales/en/app.json'), 'utf8'));
    ['pinned_group', 'pin', 'unpin', 'pin_limit', 'pin_failed'].forEach((k) => {
      assert.ok(zh.repo && zh.repo[k], 'zh 缺少 ' + k);
      assert.ok(en.repo && en.repo[k], 'en 缺少 ' + k);
    });
  });

  check('样式：置顶行与按钮存在', function () {
    assert.ok(/\.sb-repoopt-row\{/.test(HTML), '选项行布局');
    assert.ok(/\.sb-repoopt-pin\.on\{/.test(HTML), '置顶按钮选中态');
  });

  console.log('\nIssue #6687 仓库置顶回归全部通过 (' + passed + '/11)');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});