/*
 * 系统留痕事件（runtime_retry / runtime_stalled / runtime_blocked）展示契约
 *
 * 背景：这类行由 record_observability_timeline 写入，天生没有引擎、没有任务、
 * 没有执行日志；真正的执行挂在 payload.event_seq 指向的原事件上。此前前端把它
 * 当普通事件平铺渲染，用户点进去看到「无引擎 / 无日志」，读成「派了个没人接的任务」。
 *
 * 本守卫锁三条行为：
 *   1. 判定口径：只有 system 来源的这三类才算留痕（真实事件同名不算）；
 *   2. 需求时间线折叠：能定位原事件的留痕行不单独成行，原事件行尾补重派徽标；
 *      定位不到时降级成一条可跳转到原事件的紧凑行（点击落到原事件 seq）；
 *   3. 事件详情页：留痕行给出说明条与跳转，且不提供「重新派发 / A2A 重做」
 *      （在留痕行上重派会建出挂错 event_seq 的任务）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '../..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');

const ISSUES = read('src/api/frontend/app/src/views/IssuesView.vue');
const EVENT = read('src/api/frontend/app/src/views/EventView.vue');
const zhTasks = JSON.parse(read('src/api/frontend/shell/locales/zh/tasks.json'));
const enTasks = JSON.parse(read('src/api/frontend/shell/locales/en/tasks.json'));
const zhEvents = JSON.parse(read('src/api/frontend/shell/locales/zh/events.json'));
const enEvents = JSON.parse(read('src/api/frontend/shell/locales/en/events.json'));
const PIPELINE_STATUS = read('src/api/pipeline_status.py');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

// ── 1. 判定口径：从两个视图里抠出同一段判定逻辑并实跑 ──
function extractTracePredicate(src, label) {
  const types = src.match(/const TRACE_EVENT_TYPES = \[([^\]]+)\]/);
  assert.ok(types, label + ' 缺少 TRACE_EVENT_TYPES');
  const fnMatch =
    src.match(/function isSystemTraceEvent\(e\) \{[\s\S]*?\n\}/) ||
    src.match(/function isTraceRow\(d\) \{[\s\S]*?\n\}/);
  assert.ok(fnMatch, label + ' 缺少留痕判定（isSystemTraceEvent / isTraceRow）');
  const body = fnMatch[0].replace('function isTraceRow(d)', 'function isSystemTraceEvent(d)');
  const code = 'const TRACE_EVENT_TYPES = [' + types[1] + '];\n' + body + '\nTRACE_EVENT_TYPES;';
  const fn = vm.runInNewContext(
    '(function () {\n' + code + '\nreturn isSystemTraceEvent;\n})()'
  );
  return fn;
}

const isTraceIssues = extractTracePredicate(ISSUES, 'IssuesView.vue');
const isTraceEvent = extractTracePredicate(EVENT, 'EventView.vue');

check('三类系统留痕事件被判为留痕', () => {
  ['runtime_retry', 'runtime_stalled', 'runtime_blocked'].forEach((t) => {
    assert.strictEqual(isTraceIssues({ event_type: t, actor: 'grape-runtime' }), true, t);
    assert.strictEqual(isTraceEvent({ event_type: t, source: 'system' }), true, t);
  });
});

check('同名但非 system 来源的事件不算留痕', () => {
  assert.strictEqual(isTraceIssues({ event_type: 'runtime_retry', actor: 'gitcode' }), false);
  assert.strictEqual(isTraceEvent({ event_type: 'runtime_blocked', source: 'a2a' }), false);
});

check('普通事件不算留痕', () => {
  ['issue_opened', 'pull_request_updated', 'a2a_event'].forEach((t) => {
    assert.strictEqual(isTraceIssues({ event_type: t, actor: 'grape-runtime' }), false, t);
  });
  assert.strictEqual(isTraceIssues(null), false);
});

// ── 2. 需求时间线折叠 ──
check('时间线折叠留痕行并给原事件补重派徽标', () => {
  assert.ok(/_visibleSeq\[String\(e\.seq\)\]/.test(ISSUES), '缺少可见事件索引');
  assert.ok(/if \(origin && _visibleSeq\[origin\]\) return/.test(ISSUES), '缺少折叠早退');
  assert.ok(/_rows\.push\(\{ e: e, trace: true \}\)/.test(ISSUES), '缺少无法归属时的降级行');
  assert.ok(/isk-retry-badge/.test(ISSUES), '缺少原事件行的重派徽标');
  assert.ok(/const evSeq = isTrace\s*\n?\s*\? e\.origin_event_seq/.test(ISSUES), '留痕行必须跳到原事件 seq');
  assert.ok(/retry_record/.test(ISSUES), '降级行需要「重派留痕」标签');
});

check('时间线折叠后不再用 events.length 判定行尾竖线', () => {
  const seg = ISSUES.slice(ISSUES.indexOf('系统留痕行折叠'), ISSUES.indexOf('html += \'</div>\'\n  }\n  html += \'</div>'));
  assert.ok(/const isLast = i === _rows\.length - 1/.test(seg), '行尾判定必须基于折叠后的行数');
  assert.ok(!/i === events\.length - 1/.test(seg), '仍在使用未折叠的事件数');
});

// ── 3. 事件详情页：留痕页直接重定向到原事件 ──
check('留痕事件页重定向到原事件（不渲染空页）', () => {
  assert.ok(/function redirectIfTrace\(d\)/.test(EVENT), '缺少 redirectIfTrace');
  const fn = EVENT.slice(EVENT.indexOf('function redirectIfTrace(d)'));
  assert.ok(/navEvent\(origin\)/.test(fn.slice(0, 400)), '未跳转到原事件');
  assert.ok(/String\(origin\) === String\(\(d && d\.seq\)/.test(fn.slice(0, 400)), '缺少自跳保护');
  // 三个入口都要接：导航、入口就地更新、首次挂载
  const nav = EVENT.slice(EVENT.indexOf("G.API.get('/events/detail/' + seq)"));
  assert.ok(/if \(redirectIfTrace\(d\)\) return/.test(nav.slice(0, 400)), 'navEvent 未重定向');
  const apply = EVENT.slice(EVENT.indexOf('G.window.__eventViewApply = function (d)'));
  assert.ok(/if \(redirectIfTrace\(d\)\) return/.test(apply.slice(0, 300)), '__eventViewApply 未重定向');
  const mount = EVENT.slice(EVENT.indexOf('onMounted(function () {'));
  assert.ok(/if \(redirectIfTrace\(data\.value\)\) return/.test(mount.slice(0, 900)), '首次挂载未重定向');
  assert.ok(!/ev__tracebanner/.test(EVENT), '不应再有留痕说明条（直接跳走）');
});

check('留痕行不提供重新派发 / A2A 重做入口', () => {
  const redispatch = EVENT.slice(EVENT.indexOf('function redispatchVisible(d)'));
  const head = redispatch.slice(0, redispatch.indexOf('return ('));
  assert.ok(/if \(isTraceEvent\.value\) return false/.test(head), '留痕行仍可点重新派发');
  const a2a = EVENT.slice(EVENT.indexOf('const a2a ='));
  assert.ok(/!isTraceEvent\.value/.test(a2a.slice(0, a2a.indexOf('const label'))), '留痕行仍有 A2A 重做入口');
});

check('留痕行的引擎行不再显示「未派发引擎」', () => {
  const engine = EVENT.slice(EVENT.indexOf('const engineText ='));
  const head = engine.slice(0, engine.indexOf('else if (!d.engine_instance)'));
  assert.ok(/isTraceEvent\.value/.test(head), '引擎行未按留痕分支处理');
  assert.ok(/trace_no_engine/.test(head), '留痕行引擎文案缺失');
});

// ── 4. 语言包：zh/en 双包齐备 ──
check('新增词条 zh/en 双包齐备', () => {
  ['retry_record', 'retry_badge'].forEach((k) => {
    assert.ok(zhTasks[k], 'zh tasks.json 缺 ' + k);
    assert.ok(enTasks[k], 'en tasks.json 缺 ' + k);
  });
  ['trace_no_engine'].forEach((k) => {
    assert.ok(zhEvents[k], 'zh events.json 缺 ' + k);
    assert.ok(enEvents[k], 'en events.json 缺 ' + k);
  });
  // 已删除的说明条词条不得回流（页面直接跳走，不需要它）
  ['trace_record_banner', 'trace_goto_origin'].forEach((k) => {
    assert.ok(!zhEvents[k], 'zh events.json 不应再有 ' + k);
    assert.ok(!enEvents[k], 'en events.json 不应再有 ' + k);
  });
});

// ── 5. 后端：留痕不参与节点状态聚合 ──
check('节点状态聚合排除系统留痕事件', () => {
  assert.ok(/SYSTEM_TRACE_EVENT_TYPES = \("runtime_retry", "runtime_stalled", "runtime_blocked"\)/.test(PIPELINE_STATUS));
  assert.ok(/def is_system_trace_event\(/.test(PIPELINE_STATUS));
  const agg = PIPELINE_STATUS.slice(PIPELINE_STATUS.indexOf('events_by_agent = {}'));
  assert.ok(/and not is_system_trace_event\(e\)/.test(agg.slice(0, 900)), '节点聚合仍会吃留痕行');
});

check('pipeline 接口回填原事件 seq 与重派次数', () => {
  const PIPE = read('src/domains/runtime/routes/pipeline.py');
  assert.ok(/def _attach_trace_origins\(/.test(PIPE));
  assert.ok(/_attach_trace_origins\(db, db_lock, _repo_keys, events\)/.test(PIPE), '未接入事件构建流程');
  // 归属口径只有一份：路由补 payload，回填逻辑在 pipeline_status
  assert.ok(/attach_trace_origins\(events, payload_loader=_load\)/.test(PIPE), '未复用统一回填');
  assert.ok(/def attach_trace_origins\(/.test(PIPELINE_STATUS), 'pipeline_status 缺统一回填入口');
  assert.ok(/origin_event_seq/.test(PIPELINE_STATUS), '未回填 origin_event_seq');
  assert.ok(/retry_count/.test(PIPELINE_STATUS), '未回填 retry_count');
});

check('需求详情页路由也走同一回填（IssuesView 时间线才有数据）', () => {
  const ISSUES = read('src/domains/runtime/routes/issues.py');
  const bodyStart = ISSUES.indexOf('def get_issue_pipeline_by_id(');
  const bodyEnd = ISSUES.indexOf('\ndef ', bodyStart + 10);
  const body = ISSUES.slice(bodyStart, bodyEnd);
  assert.ok(/attach_trace_origins\(events, payload_loader=_load_trace_payloads\)/.test(body),
    '详情页路由未回填 origin_event_seq，前端折叠永远拿不到字段');
});

console.log('\n' + passed + '/' + passed + ' passed');