/*
 * Issue #393 — 「管理员确认完成」内联入口（源码级断言）
 *
 * 迁移说明（2026-11-11）：原测试沙箱执行 legacy issues.js 的 _renderTaskActionsInline
 * 与 _isRepoAdmin393；Vue 迁移后改为 isRepoAdmin computed + 模板按钮。断言保留原语义：
 *   1. isRepoAdmin 读 repo_member_cache，repo_key 任意平台前缀（github:/gitcode:/gitee:…）
 *      经统一 stripRepoPrefix 归一后，repo_key / bare / full_name 均可匹配
 *   2. 非终态（completed/cancelled/failed 之外）才渲染管理员确认按钮（两处入口：看板详情 + 详情页）
 *   3. 非 admin → disabled + admin_only_hint 提示；admin → 主色按钮
 *   4. 点击走 POST /issues/{id}/admin-confirm-done
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/IssuesView.vue'),
  'utf8',
);
const ROUTES = fs.readFileSync(
  path.resolve(__dirname, '../../src/domains/runtime/routes/issues.py'),
  'utf8',
);

// 入口是否被 !isTerminal(...) 覆盖：向上找最近一次终态判据，且中间没有闭合 template。
function gatedByTerminal(idx, span) {
  const before = VIEW.slice(Math.max(0, idx - (span || 900)), idx);
  const term = before.lastIndexOf('!isTerminal(');
  if (term < 0) return false;
  return term > before.lastIndexOf('</template>');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('isRepoAdmin 读 repo_member_cache 并归一化 repo_key', function () {
  const i = VIEW.indexOf('const isRepoAdmin = computed(');
  assert.ok(i > 0, '应存在 isRepoAdmin computed');
  const body = VIEW.slice(i, i + 900);
  assert.ok(body.indexOf("repo_member_cache") >= 0, '应读 localStorage 的 repo_member_cache');
  assert.ok(/stripRepoPrefix\(rk\)/.test(body), '应用统一前缀剥离（任意平台，含 gitee/gitlab）');
  assert.ok(
    /import \{ stripRepoPrefix \} from '\.\.\/lib\/repo-key\.js'/.test(VIEW),
    '前缀剥离应走 lib/repo-key.js 共享实现，禁止写死平台枚举',
  );
  assert.ok(/r\.repo_key === rk/.test(body), '应按 repo_key 匹配');
  assert.ok(/r\.full_name === bare/.test(body), '应按 full_name 匹配');
});

check('管理员按钮只在非终态渲染（两处入口，语义等价）', function () {
  const btns = [];
  const re = /:disabled="!isRepoAdmin"/g;
  let m;
  while ((m = re.exec(VIEW))) btns.push(m.index);
  assert.strictEqual(btns.length, 2, '看板详情与详情页两处都应渲染管理员按钮，实际 ' + btns.length);
  assert.ok(gatedByTerminal(btns[0]), '看板详情的入口应由 !isTerminal(...) 把关');
  assert.ok(gatedByTerminal(btns[1]), '详情页的入口应由 !isTerminal(...) 把关');
  assert.ok(
    (VIEW.match(/!isTerminal\(/g) || []).length >= 2,
    '门禁走 isTerminal 单点，不写字面量 completed/cancelled',
  );
});

check('isTerminal 把 failed 也算终态，与后端 admin-confirm 同口径', function () {
  const i = VIEW.indexOf('function isTerminal(status)');
  assert.ok(i > 0, '应有 isTerminal 定义');
  const b = VIEW.slice(i, VIEW.indexOf('\n}', i) + 2);
  ['completed', 'cancelled', 'failed'].forEach(function (s) {
    assert.ok(b.indexOf("'" + s + "'") >= 0, 'isTerminal 应含 ' + s);
  });
  const ai = ROUTES.indexOf('def admin_confirm_issue_done(');
  assert.ok(ai > 0, '应存在 admin-confirm-done 路由');
  const ab = ROUTES.slice(ai, ai + 5000);
  assert.ok(
    /if _status == 'failed':/.test(ab) && /不可直接确认完成/.test(ab),
    'failed 属终态：后端同样拒绝管理员确认（UI 门禁同口径）',
  );
});

check('非 admin → disabled + admin_only_hint', function () {
  assert.ok(/:disabled="!isRepoAdmin"/.test(VIEW), '非管理员应 disabled');
  assert.ok(/:title="isRepoAdmin \? '' : t\('admin_only_hint'\)"/.test(VIEW), '应给 admin_only_hint 提示');
});

check('点击调用 adminConfirmTaskDone → POST /admin-confirm-done', function () {
  assert.ok(/@click="adminConfirmTaskDone\(/.test(VIEW), '按钮应绑定 adminConfirmTaskDone');
  assert.ok(
    /\.post\('\/issues\/' \+ tk\.id \+ '\/admin-confirm-done'\)/.test(VIEW),
    '应 POST /issues/{id}/admin-confirm-done',
  );
});

console.log('\n#393 全部通过 (' + passed + '/5)');