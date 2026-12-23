/*
 * 权限页无组织读权限分支（Issue #7841 需求关联）：
 *   - 无 org.member.read 时组织页只展示 org_no_access_hint，不渲染角色/成员区块；
 *   - 个人权限（API Key 列表/授权）必须保留，不依赖 canRead；
 *   - loadOrg 与无读权限分支共用 initPersonalKeys 初始化能力/API Key 状态。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VUE = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/PermissionsView.vue'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/permissions.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/permissions.json'), 'utf8'));

function funcBody(source, name) {
  const start = source.indexOf('async function ' + name + '(');
  assert.ok(start >= 0, '缺少函数 ' + name);
  const rest = source.slice(start);
  const next = rest.search(/\nasync function |\nfunction /);
  return next >= 0 ? rest.slice(0, next) : rest;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('无组织读权限：组织页展示 hint 且隐藏角色/成员区块', () => {
  const hint = VUE.match(
    /v-else-if="tab === 'org' && !isPersonal && accessChecked && !canRead"[^>]*>\{\{ t\('org_no_access_hint'\) \}\}/);
  assert.ok(hint, '未找到无读权限提示分支（org_no_access_hint）');
  assert.ok(!/v-else-if="[^"]*org_no_access"/.test(VUE), '不得再引用已移除的 no_access 整页门禁');
  const roleBlock = VUE.match(/<div class="cd" v-if="([^"]*)"[^>]*>\s*<div class="cd-h"><h2>\{\{ t\('roles_permissions'\) \}\}/);
  assert.ok(roleBlock, '未找到角色区块');
  assert.ok(/canRead && canRole && !isPersonal/.test(roleBlock[1]),
    '角色区块必须受 canRead 门禁（无读权限不渲染）');
  const memberBlock = VUE.match(/<div class="cd" v-if="([^"]*)"[^>]*>\s*<div class="cd-h"><h2>\{\{ t\('member_management'\) \}\}/);
  assert.ok(memberBlock, '未找到成员区块');
  assert.ok(/\bisPersonal\b.*\|\|.*\bcanRead\b/.test(memberBlock[1]),
    '成员区块非个人空间时必须受 canRead 门禁');
});

check('无组织读权限：个人权限区块保留且不被 canRead 拦截', () => {
  const personalStart = VUE.indexOf('<template v-else>');
  assert.ok(personalStart > 0, '缺少个人页签模板 v-else 分支');
  const personal = VUE.slice(personalStart);
  assert.ok(/t\('apikey_list'\)/.test(personal), '个人页签必须保留 API Key 列表');
  const gate = personal.match(/<template v-else[^>]*v-if="([^"]*)"/);
  assert.ok(!gate || !/\bcanRead\b/.test(gate[1]),
    '个人页签不得整块受 canRead 门禁');
  const script = VUE.slice(VUE.indexOf('<script setup>'));
  assert.ok(/function initPersonalKeys\(/.test(script), '缺少 initPersonalKeys 初始化函数');
  const body = funcBody(VUE, 'initPersonalKeys');
  assert.ok(/\/authz\/capabilities/.test(body) && /\/authz\/api-tokens/.test(body),
    'initPersonalKeys 必须加载能力与 API Key');
  assert.ok(/loadKeyScopes\(/.test(body), 'initPersonalKeys 必须初始化 keyScopes');
  assert.ok(/permission_preselect_key/.test(body), 'initPersonalKeys 必须清理 preselect 状态');
  const callers = (VUE.match(/await initPersonalKeys\(/g) || []).length;
  assert.strictEqual(callers, 2, 'loadOrg 与无读权限分支各调用一次 initPersonalKeys');
  const branch = script.slice(script.indexOf('if (!canRead.value)'));
  assert.ok(/await initPersonalKeys\(\)/.test(branch), '无读权限分支必须调用 initPersonalKeys');
});

check('中英文文案存在 org_no_access_hint 且无残留 no_access', () => {
  assert.strictEqual(ZH.org_no_access_hint, '仅可查看个人权限');
  assert.strictEqual(EN.org_no_access_hint, 'Only your personal permissions are visible');
  assert.ok(!('no_access' in ZH), 'zh 不应保留未引用的 no_access');
  assert.ok(!('no_access' in EN), 'en 不应保留未引用的 no_access');
});

console.log('  ' + passed + ' passed');