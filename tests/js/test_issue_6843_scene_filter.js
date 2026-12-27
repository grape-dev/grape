/*
 * Issue #6843 — issue 列表页「场景」筛选源码级断言。
 *
 * 复现的缺陷：下拉取值域从已加载的 issue 行反推，仓库列表分页后只有本页 issue 带的
 * 场景出现在下拉里。修复要求：选项来自服务端全量去重集（scene_options），选中后
 * 下发 scene_id= 服务端过滤；选项超量时提供搜索。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/IssuesView.vue'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function fnBody(source, name) {
  const i = source.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到函数 ' + name);
  let depth = 0;
  let started = false;
  for (let j = i; j < source.length; j++) {
    if (source[j] === '{') {
      depth++;
      started = true;
    } else if (source[j] === '}') {
      depth--;
      if (started && depth === 0) return source.slice(i, j + 1);
    }
  }
  throw new Error('函数 ' + name + ' 括号不闭合');
}

check('选项来自服务端全量 set，不从已加载 issue 行反推', function () {
  const body = fnBody(VIEW, 'syncSceneOptions');
  assert.ok(/sceneOptions\.value = list/.test(body), '应消费列表响应的 scene_options');
  assert.ok(!/tasks\.value/.test(body), '不得从已加载 issue 行推导取值域');
});

check('换仓库清空旧选项与选择', function () {
  const body = fnBody(VIEW, 'syncSceneOptions');
  assert.ok(/sceneOptions\.value = \[\]/.test(body), '换仓库应丢弃旧选项');
  assert.ok(/filterScene\.value = ''/.test(body), '换仓库应清空选中场景');
});

check('选中场景下发 scene_id= 服务端过滤', function () {
  const toggle = fnBody(VIEW, 'toggleFilterScene');
  assert.ok(/resetAndLoad\(\)/.test(toggle), '选中后应重置回第一屏重拉');
  assert.ok(/&scene_id=/.test(VIEW), '列表请求应携带 scene_id 参数');
  assert.ok(/encodeURIComponent\(filterScene\.value\)/.test(VIEW), 'scene_id 应编码下发');
});

check('本地过滤按 scene_id 收敛', function () {
  assert.ok(
    /if \(filterScene\.value\) \{[\s\S]{0,160}tk\.scene_id/.test(VIEW),
    '已加载页需按 scene_id 本地兜底过滤',
  );
});

check('场景搜索框常显（无条数阈值）', function () {
  assert.ok(!/const SCENE_SEARCH_MIN/.test(VIEW), '不应再有条数阈值常量');
  assert.ok(/v-model="sceneQuery"/.test(VIEW), '搜索输入应随弹层常显');
  assert.ok(!/v-if="sceneOptions\.length > SCENE_SEARCH_MIN"/.test(VIEW), '搜索框不应受阈值控制');
check('选项超量时提供搜索输入', function () {
  assert.ok(/SCENE_SEARCH_MIN = 20/.test(VIEW), '搜索阈值应为 20');
  assert.ok(/v-if="sceneOptions\.length > SCENE_SEARCH_MIN"/.test(VIEW), '超阈值应渲染搜索框');
  assert.ok(/sceneOptionRows/.test(VIEW), '搜索应按选项名过滤');
});

check('清空场景筛选恢复全部', function () {
  const clear = fnBody(VIEW, 'clearSceneFilter');
  assert.ok(/filterScene\.value = ''/.test(clear), '清空应复位选中场景');
  assert.ok(/resetAndLoad\(\)/.test(clear), '清空后应重拉全量');
});

check('筛选摘要与清空全部覆盖场景筛选', function () {
  const start = VIEW.indexOf('const filterSummary = computed(');
  assert.ok(start >= 0, '应存在 filterSummary');
  const end = VIEW.indexOf('const sceneOptionRows', start);
  assert.ok(end > start, 'filterSummary 后应接 sceneOptionRows');
  const summary = VIEW.slice(start, end);
  assert.ok(/filterScene\.value/.test(summary), '筛选摘要应包含已选场景');
  assert.ok(/sceneOptions\.value\.find/.test(summary), '摘要应显示场景名称');
  const clear = fnBody(VIEW, 'clearAllFilters');
  assert.ok(/filterScene\.value = ''/.test(clear), '清空全部筛选应复位场景');
});

check('换仓复位清空场景状态', function () {
  const reset = fnBody(VIEW, 'resetRepoScopedState');
  assert.ok(/filterScene\.value = ''/.test(reset), '换仓应清空选中场景');
  assert.ok(/sceneQuery\.value = ''/.test(reset), '换仓应清空场景搜索');
  assert.ok(/sceneOptions\.value = \[\]/.test(reset), '换仓应清空旧场景选项');
  assert.ok(/sceneOptionsRepo = ''/.test(reset), '换仓应重置选项归属仓库');
});

console.log(`\n${passed} checks passed`);