const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'),
  'utf8',
);

function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '未找到函数 ' + name);
  const braceStart = src.indexOf('{', src.indexOf(')', start));
  let depth = 0;
  for (let i = braceStart; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('无法配对 ' + name);
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('_bootRestoreInner 在恢复仓库前先判关系', function () {
  const wrapper = extractFn(APP, '_bootRestore');
  assert.ok(
    wrapper.indexOf('_fetchOrgs()') >= 0 && wrapper.indexOf('_bootRestoreInner()') > wrapper.indexOf('_fetchOrgs()'),
    '_bootRestore 先取组织清单再进恢复体',
  );
  const body = extractFn(APP, '_bootRestoreInner');
  const gate = body.indexOf('!_hasVcsBinding()');
  const stashClear = body.indexOf("sessionStorage.removeItem('currentRepo')");
  const restore = body.indexOf('_applyAppPathRepo()');
  assert.ok(gate > 0, '_bootRestoreInner 必须有 _hasVcsBinding 门禁');
  assert.ok(gate < restore, '门禁必须在 _applyAppPathRepo 之前');
  assert.ok(stashClear > gate && stashClear < restore, '无关系时要先清残留 currentRepo');
  assert.ok(body.indexOf('goToRepos()') > gate, '无关系要落引导页');
});

check('_hasVcsBinding 不再回落到 identities 猜绑定', function () {
  const body = extractFn(APP, '_hasVcsBinding');
  assert.ok(/source === 'table' \|\| _links\.source === 'identities'/.test(body), '两种 source 都按 has_any 判定');
  assert.ok(body.indexOf('bindings') < 0, '不得再拿 bindings 猜「已接入仓库平台」');
  assert.ok(/return false;/.test(body), '快照缺失时按无关系处理');
});

console.log('\n引导门全部通过 (' + passed + '/2)');