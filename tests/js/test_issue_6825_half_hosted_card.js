/*
 * Issue #6825 — 「我的项目」卡片状态与修复入口的口径断言
 *
 * 运行：node tests/js/test_issue_6825_half_hosted_card.js
 *
 * 锁住的行为：
 *   1. 半截托管（is_hosted=false）卡片只报「未托管」+ 主按钮「加入并托管」，不叠补绑按钮；
 *   2. 已托管行凭据失效/被拒时徽标直说结论（推送凭据已失效/无该仓写权限），不只藏进 title；
 *   3. 已托管行的「补绑凭据」按钮仍在，且渲染条件限定 is_hosted=true；
 *   4. 补绑弹窗能力仍在（openBindModal 由 Dashboard 深链交接消费），不因收敛按钮而丢；
 *   5. zh/en 词条四条两侧齐备、键集合一致，status_credential_missing 不回填；
 *   6. 徽标 title 复用补绑弹窗词条（不新增状态词条）；
 *   7. 半截托管主按钮标注「托管流程未完成」；
 *   8. 本守卫已登记进 CI（lint.yml），改回即红；
 *   9. 顶部清单条数与 check() 个数一致。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const COMMON_ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/common.json'), 'utf8'));
const DASH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8'));
const CI = fs.readFileSync(path.join(ROOT, '.github/workflows/lint.yml'), 'utf8');

let passed = 0;
const t = fs.readFileSync(__filename, 'utf8'); // 自引用：用于清单计数断言
function check(name, fn) {
  fn();
  passed += 1;
  console.log('  ✓ ' + name);
}

function funcBody(name) {
  const m = VIEW.match(new RegExp('function ' + name + '\\(r\\)\\s*\\{[\\s\\S]*?\\n\\}'));
  return m ? m[0] : '';
}

function cardBlock() {
  const a = VIEW.indexOf('<!-- card-actions:start -->');
  const b = VIEW.indexOf('<!-- card-actions:end -->');
  assert.ok(a > 0 && b > a, '卡片操作区应有稳定锚点 card-actions:start/end');
  return VIEW.slice(a, b);
}

check('半截托管卡片只报未托管 + 加入并托管，不叠补绑按钮', function () {
  const blk = cardBlock();
  assert.ok(/join_and_host/.test(blk), '未托管/半截托管行应保留主按钮「加入并托管」');
  assert.ok(/v-if="needsCredentialBind\(r\)"/.test(blk),
    '补绑按钮必须以 needsCredentialBind(r) 为渲染条件，否则半截托管行会重新出现两个修复动作');
  const fn = funcBody('needsCredentialBind');
  assert.ok(/r\.is_hosted/.test(fn), 'needsCredentialBind 必须限定 is_hosted=true');
});

check('已托管行徽标直说凭据结论（失效/被拒/临期）', function () {
  const text = funcBody('repoStatusText');
  assert.ok(text, '应保留 repoStatusText');
  for (const k of ['status_credential_expired', 'status_credential_denied',
    'status_credential_expiring']) {
    assert.ok(text.includes(k), '已托管行徽标应覆盖 ' + k);
  }
  const cls = funcBody('repoStatusClass');
  assert.ok(/BROKEN_PUSH_HEALTH/.test(cls), '失效/被拒应标成需修复配色');
  assert.ok(/webhook_state/.test(cls), 'webhook 漂移判定必须保留');
  assert.ok(/!r\.is_hosted/.test(text), '未托管行徽标应只报未托管');
});

check('已托管行的补绑按钮仍在（卡片内可控）', function () {
  const blk = cardBlock();
  assert.ok(/openBindModal\(r\)/.test(blk), '卡片补绑按钮应接线 openBindModal(r)');
  assert.ok(blk.includes("t('repos.card.bind_credential')"), '卡片应引用补绑词条');
});

check('补绑弹窗能力仍在（Dashboard 深链交接消费）', function () {
  assert.ok(/function openBindModal/.test(VIEW), '补绑弹窗仍应存在');
  assert.ok(/_openPendingBind/.test(VIEW) && /consumeReposBind/.test(VIEW),
    '应保留 repos-bind-handoff 的消费端');
  assert.ok(/function rebindCredential/.test(DASH) && /stashReposBind/.test(DASH),
    'Dashboard 的«重新绑定»仍应交接 repo_key 给列表页');
});

check('zh/en 词条两侧齐备且键集合一致', function () {
  const need = ['bind_credential', 'status_credential_expired',
    'status_credential_denied', 'status_credential_expiring'];
  for (const k of need) {
    assert.ok(k in (ZH.card || {}), 'zh repos.card 应有 ' + k);
    assert.ok(k in (EN.card || {}), 'en repos.card 应有 ' + k);
  }
  assert.ok(!('status_credential_missing' in (ZH.card || {})),
    'status_credential_missing 已随半截托管口径删除，不应回流');
  assert.deepStrictEqual(Object.keys(ZH.card).sort(), Object.keys(EN.card).sort(),
    'zh/en 卡片词条键集合必须一致');
});

check('徽标 title 复用补绑弹窗词条（不新增状态词条）', function () {
  const fn = funcBody('repoStatusTitle');
  assert.ok(fn, '应保留 repoStatusTitle');
  for (const k of ['repos.bind.desc_expired', 'repos.bind.desc_denied', 'repos.bind.desc_expiring']) {
    assert.ok(fn.includes(k), 'title 应复用 ' + k);
  }
  assert.ok(/:title="repoStatusTitle\(r\)"/.test(VIEW), '徽标应挂 title');
});

check('半截托管主按钮标注「托管流程未完成」', function () {
  assert.ok(/:title="isHalfHosted\(r\) \? t\('common.host_status_partial'\) : ''"/.test(VIEW),
    '「加入并托管」按钮应在半截托管时说明流程未完成');
  const fn = funcBody('isHalfHosted');
  for (const sig of ["'credential_missing'", "'partial'", "'webhook_pending'"]) {
    assert.ok(fn.includes(sig), 'isHalfHosted 应覆盖 ' + sig);
  }
  assert.ok(COMMON_ZH.host_status_partial, 'common.host_status_partial 词条必须存在');
});

check('守卫已登记进 CI（lint.yml 跑本文件）', function () {
  assert.ok(CI.includes('tests/js/test_issue_6825_half_hosted_card.js'),
    'CI 的 node 断言清单必须包含本守卫，否则改回不会变红');
});

check('顶部清单与 check() 数量一致', function () {
  const bullets = (t.match(/^ \* {3}\d+\. /gm) || []).length;
  const checks = (t.match(/^check\('/gm) || []).length;
  assert.strictEqual(bullets, checks, '顶部清单条数必须等于 check() 个数');
});

console.log('\nIssue #6825 卡片口径断言全部通过 (' + passed + ' checks)');