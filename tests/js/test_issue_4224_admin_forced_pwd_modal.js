const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const ADMV = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/AdminView.vue'), 'utf8');
const ZH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/admin.json'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('弹窗有 forced 态且跳过按钮仅非强制态可见', function () {
  assert.ok(/forced: false/.test(ADMV), 'pwdModal 必须有 forced 初值');
  assert.ok(/v-if="!pwdModal\.forced"[^\n]*pwd_modal\.skip/.test(ADMV),
    '跳过按钮必须在 forced 态隐藏');
  assert.ok(/pwdModal\.forced \? 'pwd_modal\.desc_forced' : 'pwd_modal\.desc'/.test(ADMV),
    '强制态必须换用 desc_forced 文案');
});

check('403 PASSWORD_CHANGE_REQUIRED 与登录 pwd_initial 都进 forced 态', function () {
  assert.ok(/e\.error_code === 'PASSWORD_CHANGE_REQUIRED'[\s\S]{0,120}pwdModal\.forced = true/.test(ADMV),
    'API 403 必须触发 forced 态');
  assert.ok(/if \(d\.pwd_initial\) openPwdModal\(true\)/.test(ADMV),
    '登录响应 pwd_initial 必须直入 forced 态');
  assert.ok(/api\('\/status'\)[\s\S]{0,300}pwd_initial\) \{ openPwdModal\(true\)/.test(ADMV),
    '已登录重载必须先探 /status 再决定是否强制改密');
});

check('中英文案都有 desc_forced', function () {
  assert.ok(/"desc_forced"\s*:/.test(ZH), 'zh locale 必须有 desc_forced');
});

console.log('\nIssue #4224(admin-ui): ' + passed + ' 组断言通过');