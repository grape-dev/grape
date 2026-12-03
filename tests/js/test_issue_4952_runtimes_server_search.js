/*
 * Issue #4952 — Agent 运行时 Engines/Workers 搜索与筛选改为「服务端全量匹配后再分页」
 *
 * 验收：
 *   1. Engines 加载请求补服务端 q/type/scene/tag，Workers 补 q（type 既有）
 *   2. filterEngines 只保留排序，不再做 search/type/scene/tag 页内二次过滤
 *   3. 统计/总数使用服务端匹配结果集 total/health_stats，而非当前页条数
 *   4. applySearch 重置页码、翻页保留条件、清空恢复默认列表
 *   5. 前端筛选档位优先取服务端 facets，无 facets 回退当前页
 *   6. 后端 agent-runtimes / runtime-devices 在分页切片前完成筛选并返回 facets/health_stats
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/RuntimesView.vue'), 'utf8');
const BACKEND = fs.readFileSync(path.join(ROOT, 'src/domains/mgmt/routes/settings.py'), 'utf8');

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0,
    started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') {
      d++;
      started = true;
    } else if (VIEW[j] === '}') {
      d--;
      if (started && d === 0) return VIEW.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('Engines/Workers 两个 loader 都在 search 非空时传 q', function () {
  const eng = fnBody('loadRuntimesData');
  const dev = fnBody('loadRuntimeDevices');
  assert.ok(
    /if \(search\.value\) qs \+= '&q=' \+ encodeURIComponent\(search\.value\)/.test(eng),
    'loadRuntimesData 应下发 q',
  );
  assert.ok(
    /if \(search\.value\) qs \+= '&q=' \+ encodeURIComponent\(search\.value\)/.test(dev),
    'loadRuntimeDevices 应下发 q',
  );
});

check('Engines loader 下发服务端 type/scene/tag', function () {
  const eng = fnBody('loadRuntimesData');
  assert.ok(/'&type=' \+ encodeURIComponent\(filterType\.value\)/.test(eng), '应下发 type');
  assert.ok(/'&scene=' \+ encodeURIComponent\(filterScene\.value\.join\(','\)\)/.test(eng), '应下发 scene');
  assert.ok(/'&tag=' \+ encodeURIComponent\(filterTag\.value\.join\(','\)\)/.test(eng), '应下发 tag');
});

check('移除 filterEngines 中 search/type/scene/tag 的页内二次过滤', function () {
  const b = fnBody('filterEngines');
  assert.ok(!/\.filter\(/.test(b), '不应再对列表做过滤');
  assert.ok(!/const q = \(search\.value/.test(b), '不应再取 search 作为页内 q');
  assert.ok(!/filterType\.value/.test(b), '不应再按 type 过滤');
  assert.ok(!/filterScene\.value/.test(b), '不应再按 scene 过滤');
  assert.ok(!/filterTag\.value/.test(b), '不应再按 tag 过滤');
  assert.ok(/return list\.slice\(\)/.test(b), '仅保留排序前的列表拷贝');
});

check('筛选档位优先取服务端 facets，无 facets 回退当前页', function () {
  assert.ok(/const rtFacets = ref\(null\)/.test(VIEW), '应有 rtFacets');
  assert.ok(/const devFacets = ref\(null\)/.test(VIEW), '应有 devFacets');
  assert.ok(/rtFacets\.value = d\.facets \|\| null/.test(fnBody('loadRuntimesData')), 'Engines 应记录 facets');
  assert.ok(/devFacets\.value = d\.facets \|\| null/.test(fnBody('loadRuntimeDevices')), 'Workers 应记录 facets');
  const types = VIEW.slice(VIEW.indexOf('const availTypes = computed('), VIEW.indexOf('const engAvailScopes = computed('));
  assert.ok(/rtFacets\.value.*Array\.isArray\(rtFacets\.value\.types\)/.test(types), 'availTypes 应优先取 facets.types');
  assert.ok(/\.page_type/.test(types), '无 facets 时回退当前页 page_type');
  assert.ok(/devFacets\.value/.test(types), 'Workers 类型档位也应优先取 facets');
  const scenes = VIEW.slice(VIEW.indexOf('const availScenes = computed('), VIEW.indexOf('const availTags ='));
  assert.ok(/rtFacets\.value.*Array\.isArray\(rtFacets\.value\.scenes\)/.test(scenes), 'availScenes 应优先取 facets.scenes');
  assert.ok(/scene_tags/.test(scenes), '无 facets 时回退当前页 scene_tags');
});

check('统计/总数改用服务端 total/health_stats', function () {
  assert.ok(/const rtHealthStats = ref\(null\)/.test(VIEW), '应有 rtHealthStats');
  assert.ok(/const devHealthStats = ref\(null\)/.test(VIEW), '应有 devHealthStats');
  assert.ok(/rtHealthStats\.value = d\.health_stats/.test(fnBody('loadRuntimesData')), 'Engines 应记录 health_stats');
  assert.ok(/devHealthStats\.value = d\.health_stats/.test(fnBody('loadRuntimeDevices')), 'Workers 应记录 health_stats');

  const total = VIEW.slice(VIEW.indexOf('const summaryTotal = computed('), VIEW.indexOf('const summaryCounts = computed('));
  assert.ok(/stats\.total/.test(total), 'summaryTotal 应优先用服务端 total');
  assert.ok(/rtTotal\.value : devTotal\.value/.test(total), '无 health_stats 时回退接口 total');

  const counts = VIEW.slice(VIEW.indexOf('const summaryCounts = computed('));
  const cb = counts.slice(0, counts.indexOf('\n})') + 3);
  assert.ok(/summaryStats\.value/.test(cb), 'summaryCounts 应用服务端 health_stats');
  assert.ok(/counts\[k\] = stats\[k\]/.test(cb), '分布计数应取 health_stats 各态');
});

check('汇总栏渲染使用 summaryTotal', function () {
  assert.ok(/v-if="summaryTotal > 0"/.test(VIEW), '统计栏显隐应看服务端匹配总数');
  assert.ok(/t\('stats\.total', \{ count: summaryTotal \}\)/.test(VIEW), '总数应显示 summaryTotal');
});

check('applySearch 重置页码 / 翻页保留条件 / 清空恢复默认', function () {
  const apply = fnBody('applySearch');
  assert.ok(/search\.value = searchDraft\.value/.test(apply), '提交草稿到 search');
  assert.ok(/resetPageAndReload\(\)/.test(apply), '提交后应重置页码并重拉');

  const reset = fnBody('resetPageAndReload');
  assert.ok(/page\.value = 1/.test(reset) && /devPage\.value = 1/.test(reset), '重置页码为 1');

  const go = fnBody('goPage');
  assert.ok(/loadRuntimesData\(\)/.test(go) && /loadRuntimeDevices\(\)/.test(go), '翻页复用同一 loader');

  const clear = fnBody('clearFilters');
  assert.ok(/search\.value = ''/.test(clear) && /searchDraft\.value = ''/.test(clear), '清空应重置关键词');
  assert.ok(/filterType\.value = ''/.test(clear), '清空应重置类型');
  assert.ok(/filterScene\.value = \[\]/.test(clear), '清空应重置场景');
  assert.ok(/resetPageAndReload\(\)/.test(clear), '清空后重拉默认列表');
});

check('后端两个接口在分页切片前筛选并返回 facets/health_stats', function () {
  function headerHasQ(defName) {
    const i = BACKEND.indexOf('def ' + defName + '(');
    if (i < 0) return false;
    const end = BACKEND.indexOf('):', i);
    const header = BACKEND.slice(i, end > 0 ? end : i + 400);
    return /q: str/.test(header);
  }
  assert.ok(headerHasQ('get_agent_runtimes'), 'get_agent_runtimes 应保留 q 参数');
  assert.ok(headerHasQ('get_runtime_devices'), 'get_runtime_devices 应保留 q 参数');

  const eng = BACKEND.slice(BACKEND.indexOf('def get_agent_runtimes('), BACKEND.indexOf('def _engine_type_of('));
  const dev = BACKEND.slice(BACKEND.indexOf('def get_runtime_devices('), BACKEND.indexOf('def _device_engine_types('));
  for (const [name, body] of [['agent-runtimes', eng], ['runtime-devices', dev]]) {
    const qi = body.indexOf('if _q:') >= 0 ? body.indexOf('if _q:') : body.indexOf('if q:');
    const fi = body.indexOf('facets = {');
    const pi = body.indexOf('page_size and page_size > 0');
    assert.ok(qi > 0, name + ' 应有 q 过滤');
    assert.ok(fi > qi, name + ' 的 facets 应在 q 过滤之后');
    assert.ok(pi > fi, name + ' 的 facets 应先于分页切片');
    assert.ok(/facets"?: facets|"facets": facets/.test(body), name + ' 响应应带 facets');
    assert.ok(/health_stats/.test(body), name + ' 应返回 health_stats');
  }
  assert.ok(/"types"/.test(eng) && /"scenes"/.test(eng) && /"tags"/.test(eng), 'facets 应含 types/scenes/tags');
  assert.ok(/type: str/.test(eng) && /scene: str/.test(eng) && /tag: str/.test(eng), 'agent-runtimes 应支持 type/scene/tag');
});

console.log('\n#4952 全部通过 (' + passed + '/8)');