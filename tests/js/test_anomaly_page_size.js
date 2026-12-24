const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/ObservabilityView.vue'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('分页态与总页数存在', function () {
  assert.ok(/const anomalyPage = ref\(0\)/.test(VIEW), 'anomalyPage 应从 0 开始');
  assert.ok(/anomalyTotalPages/.test(VIEW), '应有总页数');
});

check('按页切片渲染（anomalyPageItems）', function () {
  assert.ok(/const anomalyPageItems = computed\(/.test(VIEW), '应有分页切片 computed');
  assert.ok(/v-for="s in anomalyPageItems"/.test(VIEW), '列表应按页渲染');
});

check('每页条数选择器（10/20/50）', function () {
  assert.ok(/const ANOMALY_PAGE_SIZES = \[10, 20, 50\]/.test(VIEW), '应有 10/20/50 三档');
  assert.ok(/@change="setAnomalyPageSize"/.test(VIEW), '选择器应绑定切换函数');
  const i = VIEW.indexOf('function setAnomalyPageSize(');
  assert.ok(i > 0 && /anomalyPage\.value = 0/.test(VIEW.slice(i, i + 240)), '换页大小应回到第 1 页');
});

check('上一页/下一页边界禁用 + 页码', function () {
  assert.ok(/:disabled="anomalyPage === 0"/.test(VIEW), '首页禁用上一页');
  assert.ok(/:disabled="anomalyPage >= anomalyTotalPages - 1"/.test(VIEW), '末页禁用下一页');
  assert.ok(/\{\{ anomalyPage \+ 1 \}\} \/ \{\{ anomalyTotalPages \}\}/.test(VIEW), '应显示 N / M');
});

console.log('\n#123 全部通过 (' + passed + '/3)');