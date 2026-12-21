/*
 * Issue #6825 → #7037 口径修正 — 「我的项目」卡片状态与修复入口的断言
 *
 * 运行：node tests/js/test_issue_6825_half_hosted_card.js
 *
 * 锁住的行为（#7037 追加口径已覆盖 #6825 原口径，本守卫随之改判）：
 *   1. 卡片主结论按「托管行存在」判定（isManaged → in_managed）：托管不完整的仓显示
 *      「已托管」+ 感叹号信标，不再显示「未托管」+「加入并托管」（用户会读成被解绑）；
 *   2. 卡片上不再有第二个凭据入口：「补绑凭据」按钮已收进设置页「仓库接入」；
 *   3. 补绑弹窗能力仍在（openBindModal 由 Dashboard 深链交接消费）；
 *   4. 徽标 title 复用感叹号信标词条，不新增状态词条；
 *   5. zh/en 词条两侧齐备且键集合一致，status_credential_missing 不回填；
 *   6. 视图不再引用已删除的 status_credential_missing 键（防裸 key 回流）；
 *   7. 本守卫已登记进 CI（lint.yml），改回即红。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const DASH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8'));
const CI = fs.readFileSync(path.join(ROOT, '.github/workflows/lint.yml'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed += 1;
  console.log('  ✓ ' + name);
}

// 按「函数/常量声明起点 → 下一条声明」切片：签名变化（去参、改箭头函数）不再假红。
function funcBody(name) {
  const re = new RegExp('^\\s*(?:export\\s+)?(?:function\\s+' + name + '\\b|const\\s+' + name + '\\s*=)', 'm');
  const m = re.exec(VIEW);
  if (!m) return '';
  const rest = VIEW.slice(m.index + m[0].length);
  const end = rest.search(/^(?:function\s+\w+|const\s+\w+\s*=|\/\/ ──)/m);
  return m[0] + (end < 0 ? rest : rest.slice(0, end));
}
function cardBlock() {
  const a = VIEW.indexOf('<!-- card-actions:start -->');
  const b = VIEW.indexOf('<!-- card-actions:end -->');
  assert.ok(a > 0 && b > a, '卡片操作区应有稳定锚点 card-actions:start/end');
  return VIEW.slice(a, b);
}

check('主结论按托管行存在判定（isManaged → lib/repos-managed 的 in_managed）', function () {
  // CS1-14：判定本体收进 lib/repos-managed.js，视图只保留别名；这里同时确认
  // 别名没被换成本地重新实现（否则又会出现三处兜底口径不一致）。
  const managed = funcBody('isManaged');
  assert.ok(managed, '应有 isManaged 单一判定');
  assert.ok(/isRepoManaged/.test(managed), 'isManaged 必须复用 lib/repos-managed');
  const LIB = fs.readFileSync(
    path.join(ROOT, 'src/api/frontend/app/src/lib/repos-managed.js'), 'utf8');
  assert.ok(/in_managed/.test(LIB), 'lib 判定必须以 in_managed 为准');
  const text = funcBody('repoStatusText');
  assert.ok(/isManaged\(r\)/.test(text), '徽标文本必须走 isManaged');
  assert.ok(!/r\.is_hosted/.test(text), '徽标不得再用 is_hosted（=凭据齐备）当主结论');
  const cls = funcBody('repoStatusClass');
  assert.ok(/isManaged\(r\)/.test(cls), '徽标配色必须走 isManaged');
  assert.ok(/isHalfHosted\(r\)/.test(cls), '缺项时配色应走 isHalfHosted');
});

check('托管不完整的仓显示「已托管」+ 感叹号，不再出现两个动作', function () {
  const blk = cardBlock();
  assert.ok(/project-card-beacon/.test(VIEW), '应有感叹号信标');
  assert.ok(/v-if="isHalfHosted\(r\)"/.test(VIEW), '信标渲染条件应为 isHalfHosted');
  const join = blk.indexOf('join_and_host');
  assert.ok(join > 0, '未托管行仍保留「加入并托管」主按钮');
  assert.ok(/v-else-if="r\.can_host"/.test(blk), '「加入并托管」只在非托管行出现');
  assert.ok(/v-if="isManaged\(r\)"/.test(blk), '「进入项目」只在托管行出现');
});

check('卡片不再有第二个凭据入口（补绑按钮已进设置页）', function () {
  const blk = cardBlock();
  assert.ok(!/bind_credential/.test(blk), '卡片不应再出现「补绑凭据」按钮');
  assert.ok(!/needsCredentialBind/.test(VIEW), '旧的 needsCredentialBind 判定应已删除');
  const half = funcBody('isHalfHosted');
  assert.ok(/isManaged\(r\)/.test(half), '信标要求托管行存在（未托管行不亮感叹号）');
  assert.ok(/credential_complete/.test(half), '信标认后端 credential_complete');
  assert.ok(/CREDENTIAL_HOST_STATUS\.MISSING/.test(half), '覆盖缺 webhook 的待修复态');
  assert.ok(/CREDENTIAL_HOST_STATUS\.ADMIN_REQUIRED/.test(half), '覆盖需管理员授权终态');
  assert.ok(!/hs === '(credential_missing|partial|webhook_pending)'/.test(half),
    'isHalfHosted 不应再写裸 host_status 字面量');
});

check('补绑弹窗能力仍在（Dashboard 深链交接消费）', function () {
  assert.ok(/function openBindModal/.test(VIEW), '补绑弹窗仍应存在');
  assert.ok(/_openPendingBind/.test(VIEW) && /consumeReposBind/.test(VIEW),
    '应保留 repos-bind-handoff 的消费端');
  assert.ok(/function rebindCredential/.test(DASH) && /stashReposBind/.test(DASH),
    'Dashboard 的«重新绑定»仍应交接 repo_key 给列表页');
});

check('徽标 title 复用感叹号信标词条，不新增状态词条', function () {
  const title = funcBody('repoStatusTitle');
  assert.ok(/half_hosted_beacon/.test(title), 'title 应复用感叹号信标词条');
  assert.ok(/:title="repoStatusTitle\(r\)"/.test(VIEW), '徽标应挂 title');
  const desc = funcBody('credentialDesc');
  assert.ok(/credentialDesc\(/.test(funcBody('bindModalHint')),
    '补绑弹窗说明应复用 credentialDesc，不另写一份分派');
});

check('zh/en 词条两侧齐备且键集合一致', function () {
  const need = ['bind_credential', 'status_credential_expired',
    'status_credential_denied', 'status_credential_expiring', 'half_hosted_beacon'];
  for (const k of need) {
    assert.ok(k in (ZH.card || {}), 'zh repos.card 应有 ' + k);
    assert.ok(k in (EN.card || {}), 'en repos.card 应有 ' + k);
  }
  assert.ok(!('status_credential_missing' in (ZH.card || {})),
    'status_credential_missing 已随半截托管口径删除，不应回流');
  assert.deepStrictEqual(Object.keys(ZH.card).sort(), Object.keys(EN.card).sort(),
    'zh/en 卡片词条键集合必须一致');
});

check('视图不再引用已删除的 status_credential_missing 键', function () {
  assert.ok(!VIEW.includes('status_credential_missing'),
    '该键已随半截托管口径删除；视图重新引用会渲染裸 key，守卫必须拦');
});

check('守卫已登记进 CI（lint.yml 跑本文件）', function () {
  assert.ok(CI.includes('tests/js/test_issue_6825_half_hosted_card.js'),
    'CI 的 node 断言清单必须包含本守卫，否则改回不会变红');
});

console.log('\nIssue #6825/#7037 卡片口径断言全部通过 (' + passed + ' checks)');