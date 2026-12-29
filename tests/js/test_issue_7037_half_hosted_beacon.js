/*
 * Issue #7037 — 半截托管感叹号信标 + 设置页「仓库接入」单一修复动作
 *
 * 运行：node tests/js/test_issue_7037_half_hosted_beacon.js
 *
 * 锁住的行为：
 *   1. 半截托管卡片挂感叹号信标；点击写入 currentRepo 后跳设置页；
 *   2. 信标渲染条件复用 isHalfHosted，并覆盖后端终态 admin_required；
 *   3. 设置页按 credential_missing_fields 渲染缺失清单；
 *   - 设置页把修复收成一个按钮（先平台自愈、再用我的账号托管），不再让人挑；
 *   5. 动作接口落在 /repos/{owner}/{name}/webhook/rebuild|webhook/secret|rehost；
 *   6. zh/en 新增词条两侧齐备且键集合一致；
 *   7. credential-health 常量声明 admin_required（不写裸字面量）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const SETTINGS = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/SettingsView.vue'), 'utf8');
const HEALTH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/lib/credential-health.js'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/settings.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/settings.json'), 'utf8'));
const ZH_REPOS = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8'));
const EN_REPOS = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8'));
const CI = fs.readFileSync(path.join(ROOT, '.github/workflows/lint.yml'), 'utf8');
const DASH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');
const HANDOFF = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/lib/repos-bind-handoff.js'), 'utf8');
const _COVERAGE_GATE = fs.readFileSync(
  path.join(ROOT, 'tests/api/test_issue_7037_error_code_locale_coverage.py'), 'utf8');
const GUARD = fs.readFileSync(
  path.join(ROOT, 'src/domains/mgmt/user/repo_credential_guard.py'), 'utf8');
const PIPE = fs.readFileSync(path.join(ROOT, 'src/api/pipeline_executor.py'), 'utf8');
const WEBHOOK = fs.readFileSync(
  path.join(ROOT, 'src/domains/runtime/routes/webhook.py'), 'utf8');
const A2A_DISPATCH = fs.readFileSync(
  path.join(ROOT, 'src/domains/runtime/a2a_dispatch.py'), 'utf8');
const REPOS_PY = fs.readFileSync(
  path.join(ROOT, 'src/domains/mgmt/routes/repos.py'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed += 1;
  console.log('  ✓ ' + name);
}
function funcBody(src, name) {
  const re = new RegExp('^\\s*(?:export\\s+)?(?:function\\s+' + name + '\\b|const\\s+' + name + '\\s*=)', 'm');
  const m = re.exec(src);
  if (!m) return '';
  const rest = src.slice(m.index + m[0].length);
  const end = rest.search(/^(?:function\s+\w+|const\s+\w+\s*=|\/\/ ──)/m);
  return m[0] + (end < 0 ? rest : rest.slice(0, end));
}
function cardBlock() {
  const a = VIEW.indexOf('<!-- card-actions:start -->');
  const b = VIEW.indexOf('<!-- card-actions:end -->');
  assert.ok(a > 0 && b > a, '卡片操作区应有稳定锚点 card-actions:start/end');
  return VIEW.slice(a, b);
}

check('半截托管卡片挂感叹号信标并跳设置页', function () {
  assert.ok(/project-card-beacon/.test(VIEW), '应有感叹号信标元素');
  assert.ok(VIEW.includes("t('repos.card.half_hosted_beacon')"), '信标应引用专属词条');
  // 复审 CS1-14：交接收进 lib/repos-bind-handoff.js（setItem + 写库兜底单点），
  // 视图侧只调 stashCurrentRepo，不再自己拼 state。
  assert.ok(/stashCurrentRepo/.test(HANDOFF), '交接实现在共享模块');
  assert.ok(/CURRENT_REPO_KEY = 'currentRepo'/.test(HANDOFF), '交接键名单源');
  assert.ok(/sessionStorage\.setItem\(CURRENT_REPO_KEY/.test(HANDOFF), '交接真正写入');
  const fn = funcBody(VIEW, 'openRepoAccess');
  assert.ok(/stashCurrentRepo\(/.test(fn), '跳转前应交接当前仓库');
  assert.ok(/nav\('settings'\)/.test(fn), '信标应跳设置页');
});

check('信标只在半截托管/需授权行出现', function () {
  assert.ok(/v-if="isHalfHosted\(r\)"/.test(VIEW), '信标渲染条件应为 isHalfHosted');
  const fn = funcBody(VIEW, 'isHalfHosted');
  assert.ok(fn.includes('CREDENTIAL_HOST_STATUS.ADMIN_REQUIRED'), '覆盖需管理员授权终态');
  assert.ok(fn.includes('CREDENTIAL_HOST_STATUS.MISSING'), '半截托管两态布尔不漏');
});

check('凭据齐备时残留流程态不再亮信标（列表与工作台结论一致）', function () {
  // 齐备行即便 host_status 残留 'webhook_pending'/'partial'，列表信标也不得点亮；
  // 工作台只认 webhook_state 时两者结论须一致，缺 webhook 由 missing[] 表达。
  const fn = funcBody(VIEW, 'isHalfHosted');
  assert.ok(/credential_complete === true/.test(fn), '凭据齐备必须先短路');
  const i0 = fn.indexOf('credential_complete === true');
  const i1 = fn.indexOf('const hs = hostStatusOf(r)', i0);
  const gate = i1 > i0 ? fn.slice(i0, i1) : fn.slice(i0);
  assert.ok(/ADMIN_REQUIRED/.test(gate), '齐备行只保留需人工授权的终态');
  assert.ok(!/WEBHOOK_PENDING/.test(gate), '齐备行不得再被 webhook_pending 点亮');
  assert.ok(!/PARTIAL/.test(gate), '齐备行不得再被 partial 点亮');
});

check('凭据齐备时信标行为上不亮（函数实跑，不只结构断言）', function () {
  // 结构断言挡不住逻辑写反：这里把 isHalfHosted 抠出来在沙箱里真跑一遍。
  const body = funcBody(VIEW, 'isHalfHosted');
  const stub = [
    "const CREDENTIAL_HOST_STATUS={MISSING:'credential_missing',PARTIAL:'partial',",
    "WEBHOOK_PENDING:'webhook_pending',ADMIN_REQUIRED:'admin_required'};",
    'function isManaged(){return true}',
    'function isCredentialInvalid(){return false}',
    "function hostStatusOf(r){return r.host_status||''}",
  ].join('\n');
  const fn = new Function(stub + '\n' + body + '\nreturn isHalfHosted')();

  const complete = {credential_complete: true, missing: []};
  assert.strictEqual(fn({...complete, host_status: 'webhook_pending'}), false,
    '凭据齐备 + 残留 webhook_pending 不得亮信标');
  assert.strictEqual(fn({...complete, host_status: 'partial'}), false,
    '凭据齐备 + 残留 partial 不得亮信标');
  assert.strictEqual(fn({...complete, host_status: 'admin_required'}), true,
    '凭据齐备 + 需人工授权仍要亮');
  assert.strictEqual(fn({credential_complete: false, missing: ['webhook'],
    host_status: 'webhook_pending'}), true, '真缺 webhook 仍要亮');
  assert.strictEqual(fn({host_status: 'webhook_pending', credential_missing: true}), true,
    '老接口（无 credential_complete）仍按旧口径亮');
});

check('设置页按缺失清单渲染', function () {
  assert.ok(/missingFields/.test(SETTINGS), '应消费 credential_missing_fields');
  assert.ok(SETTINGS.includes("t('settings.host.missing_title')"), '应显示缺失项标题');
  const fn = funcBody(SETTINGS, 'missingLabel');
  assert.ok(/settings\.host\.missing_/.test(fn), '缺失项按统一词条映射');
});

check('修复只暴露一个按钮，两步编排在同一个动作里', function () {
  assert.ok(SETTINGS.includes("t('settings.host.action_repair_all')"), '应有「一键修复托管」主按钮');
  assert.ok(!/action_rebuild_webhook|action_generate_secret|action_rehost_self/.test(SETTINGS),
    '三个分步按钮必须收掉——用户不该自己挑点哪个');
  assert.ok(!/@click="rebuildWebhook"|@click="generateSignatureSecret"|@click="rehostWithMe"/.test(SETTINGS),
    '分步动作的点击入口必须删除');
  const fn = funcBody(SETTINGS, 'repairHosting');
  assert.ok(/webhook\/rebuild/.test(fn), '第一步：重建 webhook（含验签密钥）');
  assert.ok(/repair-host/.test(fn), '第二步：只走 repair-host 自愈，不动 host_user_id');
  assert.ok(!/'rehost'/.test(fn) && !/\/rehost\b/.test(fn),
    'Issue #8322：一键修复不得自动调用 rehost 静默换主');
  assert.ok(fn.indexOf('webhook/rebuild') < fn.indexOf('repair-host'),
    '顺序必须先重建 webhook、再 repair-host 自愈');
  assert.ok(/missing/.test(fn) && /action_still_missing/.test(fn), '仍缺项要如实回执');
  assert.ok(/action_repair_hint/.test(SETTINGS), '主按钮下应有一行人话说明它做了什么');
  const url = funcBody(SETTINGS, '_actionUrl');
  assert.ok(/\/repos\//.test(url) && /suffix/.test(url), '动作 URL 应按仓库拼装');
});

check('需管理员授权在设置页显性呈现', function () {
  const fn = funcBody(SETTINGS, 'adminRequired');
  assert.ok(/CREDENTIAL_HOST_STATUS\.ADMIN_REQUIRED/.test(fn),
    '应识别后端终态（用 credential-health 的常量，不写裸字面量）');
  assert.ok(SETTINGS.includes("t('settings.host.admin_required')"), '应有需授权文案');
});

check('zh/en 词条两侧齐备且键集合一致', function () {
  const need = ['repo_access_title', 'missing_title', 'missing_webhook',
    'missing_webhook_secret', 'missing_push_credential', 'admin_required',
    'action_repair_all', 'action_repair_hint',
    'action_running', 'action_ok', 'action_failed', 'action_still_missing'];
  for (const k of need) {
    assert.ok(k in ZH.host, 'zh settings.host 应有 ' + k);
    assert.ok(k in EN.host, 'en settings.host 应有 ' + k);
  }
  assert.deepStrictEqual(Object.keys(ZH.host).sort(), Object.keys(EN.host).sort(),
    'settings.host 键集合必须一致');
  assert.ok('half_hosted_beacon' in ZH_REPOS.card && 'half_hosted_beacon' in EN_REPOS.card,
    'repos.card 应两侧齐备 half_hosted_beacon');
});

check('credential-health 声明 admin_required 常量', function () {
  assert.ok(/ADMIN_REQUIRED: 'admin_required'/.test(HEALTH),
    '前端常量单一来源应含需授权终态');
});

check('守卫已登记进 CI（lint.yml 跑本文件）', function () {
  assert.ok(CI.includes('tests/js/test_issue_7037_half_hosted_beacon.js'),
    'CI 的 node 断言清单必须包含本守卫');
});

check('主结论按「托管行存在」判定，半截托管不再渲染成未托管', function () {
  const card = cardBlock();
  assert.ok(!/bind_credential/.test(card), '卡片不应再出现「补绑凭据」按钮（凭据入口只在设置页）');
  const st = funcBody(VIEW, 'repoStatusText');
  assert.ok(/isManaged\(r\)/.test(st), '徽标判定应走 isManaged');
  assert.ok(/isManaged\(r\)\s*\?\s*t\('repos\.card\.status_hosted'\)\s*:\s*t\('repos\.card\.status_not_joined'\)/.test(st),
    '未托管文案只能在 !isManaged（三元 false 支）出现');
  const half = funcBody(VIEW, 'isHalfHosted');
  assert.ok(/isManaged\(r\)/.test(half), '信标要求托管行存在');
  assert.ok(/credential_complete/.test(half), '信标认后端 credential_complete');
  // CS1-06（复审 Required）：实测失效（401/403 投影）与缺项同亮信号灯，
  // 卡片不能把「已绑但用不了」渲染成绿色「已托管」。
  const invalid = funcBody(VIEW, 'isCredentialInvalid');
  assert.ok(/CREDENTIAL_HOST_STATUS\.EXPIRED/.test(invalid) && /CREDENTIAL_HOST_STATUS\.DENIED/.test(invalid),
    '失效判定必须同时认 expired 与 denied');
  assert.ok(/isCredentialInvalid\(r\)/.test(half), '信标必须接住失效态（CS1-06）');
  const title = funcBody(VIEW, 'repoStatusTitle');
  assert.ok(/status_credential_(expired|denied)/.test(title),
    '失效态要有自己的说明文案，不能套「凭据未补全」');
  const managed = funcBody(VIEW, 'isManaged');
  // CS1-14：判定本体在 lib/repos-managed.js（in_managed 为权威），视图只保留别名。
  assert.ok(/isRepoManaged/.test(managed), '主结论必须复用 lib 的单一判定');
  const LIB = fs.readFileSync(
    path.join(ROOT, 'src/api/frontend/app/src/lib/repos-managed.js'), 'utf8');
  assert.ok(/in_managed/.test(LIB), '判定本体须以 in_managed 为准');
  assert.ok(VIEW.includes('filter((r) => isManaged(r))'),
    '统计与「只看已托管」过滤同口径');
});

check('补绑成功判定读 credential_complete 而非 is_hosted', function () {
  const fn = funcBody(VIEW, '_afterBind');
  assert.ok(/credential_complete/.test(fn), '补绑回执应读 credential_complete');
  assert.ok(!/d && d\.is_hosted/.test(fn), '不得再用 is_hosted 判定补齐');
});

check('工作区顶部提示复用 settings.host.half_hosted_hint 与同一跳转', function () {
  assert.ok(VIEW.includes("t('repos.card.half_hosted_beacon')"), '列表信标词条');
  assert.ok(SETTINGS.includes("t('settings.host.half_hosted_hint')") ||
    DASH.includes('settings.host.half_hosted_hint'),
    '工作区顶部提示引用同一 i18n 键');
  assert.ok(ZH.host.half_hosted_hint === ZH_REPOS.card.half_hosted_beacon,
    'zh 提示与列表信标必须字面一致');
  assert.ok(EN.host.half_hosted_hint === EN_REPOS.card.half_hosted_beacon,
    'en 提示与列表信标必须字面一致');
  const fn = funcBody(DASH, 'openRepoAccessFromWorkspace');
  assert.ok(/stashCurrentRepo\(/.test(fn), '跳转前走同一交接函数');
  assert.ok(/nav\('settings'\)/.test(fn), '跳转目标与列表信标一致');
});

check('写仓前兜底 409 REPO_CREDENTIAL_INCOMPLETE 已落地', function () {
  assert.ok(/REPO_CREDENTIAL_INCOMPLETE/.test(GUARD), '守卫模块应有错误码');
  assert.ok(/REPO_WRITERS/.test(GUARD) && /def is_write_repo_agent/.test(GUARD),
    '只拦写仓 Agent，只读分析不拦');
  assert.ok(/require_repo_credentials_complete/.test(PIPE), '流水线派发接入守卫');
  assert.ok(/require_repo_credentials_complete/.test(A2A_DISPATCH),
    'A2A 派发接入守卫（a2a_dispatch）');
  assert.ok(/run_a2a_dispatch/.test(WEBHOOK),
    'webhook 路由委托 a2a_dispatch');
  assert.ok(/host-request/.test(REPOS_PY), 'D3 host-request 端点已落地');
});


check('「一键修复」失败文案按错误码本地化（不留中文单语回退）', function () {
  // 复审第6轮 D1：这条路径可达的码必须全部有词条，且末级要能落到全局 error.<code> 表；
  // 否则 en 界面会回退后端中文 message。
  const fn = funcBody(SETTINGS, '_errText');
  assert.ok(/message_key/.test(fn), '优先消费后端本地化键');
  assert.ok(/_ERR_KEYS\[code\]/.test(fn), '按 error_code 映射词条');
  assert.ok(/tOr\('error\.' \+ code/.test(fn), '末级回退全局 error.<code> 表');
  // 码集合不在这里手抄：那样后端新增码时本断言仍绿（真实发生过）。
  // 「可达码 ⊆ 词条」由 tests/api/test_issue_7037_error_code_locale_coverage.py
  // 从后端 raise 站点派生校验；这里只钉前端兜底链的形态与入口存在。
  assert.ok(_COVERAGE_GATE.indexOf('ACTION_ENDPOINTS') > 0,
    '覆盖门禁必须从四个动作入口出发派生可达码');
  assert.ok(_COVERAGE_GATE.indexOf('_closure') > 0,
    '必须沿调用图闭包抽取（入口自己通常不抛码）');
  // 词条本身中英双语都要在（en 不能缺键）
  ['err_credential_rejected', 'err_webhook_action_failed', 'err_repo_key_invalid',
    'err_repo_moved', 'err_repo_deleted', 'err_not_repo_owner'].forEach(function (k) {
    assert.ok(ZH.host[k], 'zh 缺词条: ' + k);
    assert.ok(EN.host[k], 'en 缺词条: ' + k);
  });
});

check('D2 信标前景取主题令牌（暗色档不得与固定 #000 混合）', function () {
  var block = (VIEW.match(/\.project-card-beacon\s*\{[\s\S]*?\}/) || [''])[0];
  assert.ok(block, '找不到 .project-card-beacon 样式块');
  assert.ok(/color:\s*var\(--c-text\)/.test(block),
    '前景必须取主题令牌 var(--c-text)（与 #000 混合时暗色档实测 2.05–2.64:1）');
  assert.ok(!/#000\b/.test(block), '前景不得与固定 #000 混合——那是单档取值');
});

console.log('\nIssue #7037 信标/设置页单一修复动作断言全部通过 (' + passed + ' checks)');
