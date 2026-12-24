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