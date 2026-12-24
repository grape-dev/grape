
const assert = require('assert');

function buildCredBody(akVal, skVal) {
  const body = {};
  if (akVal !== '********') body.huawei_cloud_ak = akVal;
  if (skVal !== '********') body.huawei_cloud_sk = skVal;
  return body;
}


console.log('Issue #237: saveCredentials body 构建逻辑测试\n');

let body = buildCredBody('********', '********');
assert.ok(!('huawei_cloud_ak' in body), '******** mask: AK should not be sent');
assert.ok(!('huawei_cloud_sk' in body), '******** mask: SK should not be sent');
console.log('  PASS: ******** 掩码值不传字段（未修改语义）');

body = buildCredBody('', '');
assert.strictEqual(body.huawei_cloud_ak, '', 'empty: AK should be empty string');
assert.strictEqual(body.huawei_cloud_sk, '', 'empty: SK should be empty string');
console.log('  PASS: 空字符串传空值（清除语义）');

body = buildCredBody('AKID_real123', 'SK_real456');
assert.strictEqual(body.huawei_cloud_ak, 'AKID_real123');
assert.strictEqual(body.huawei_cloud_sk, 'SK_real456');
console.log('  PASS: 真实值正常传递');

body = buildCredBody('AK-demo-access-key-xxxx', 'SK-demo-secret-key-xxxx');
assert.strictEqual(body.huawei_cloud_ak, 'AK-demo-access-key-xxxx');
assert.strictEqual(body.huawei_cloud_sk, 'SK-demo-secret-key-xxxx');
console.log('  PASS: 占位符值照传（由后端 _is_placeholder 拒绝）');

body = buildCredBody('', '********');
assert.strictEqual(body.huawei_cloud_ak, '', 'mixed: AK cleared');
assert.ok(!('huawei_cloud_sk' in body), 'mixed: SK not sent (unmodified)');
console.log('  PASS: 混合场景（清除/未修改）');

body = buildCredBody('   '.trim(), '********');
assert.strictEqual(body.huawei_cloud_ak, '', 'whitespace: AK trimmed to empty = clear');
console.log('  PASS: 空白输入 trim 后清除');

console.log('\n全部通过 (6/6)\n');
