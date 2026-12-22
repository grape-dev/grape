/*
 * 系统留痕事件（runtime_retry / runtime_stalled / runtime_blocked / runtime_disposal）展示契约
 *
 * 背景：这类行由 record_observability_timeline 写入，天生没有引擎、没有任务、
 * 没有执行日志；真正的执行挂在原事件上。此前前端把它当普通事件平铺渲染，
 * 用户点进去看到「无引擎 / 无日志」，读成「派了个没人接的任务」。
 *
 * 口径单一来源（QA #5402 第二轮 CS1-11）：后端 attach_trace_origins 下发
 * `is_trace` / `trace_kind` / `trace_marks` / `origin_event_seq`，前端只消费，
 * 不再各自维护事件类型表。本守卫锁四条行为：
 *   1. 前端判定只认后端字段（不再按 event_type + actor 自行推断）；
 *   2. 需求时间线折叠：能定位原事件的留痕行不单独成行，原事件行尾按种类补徽标；
 *      定位不到时降级成一条可跳转到原事件的紧凑行；
 *   3. 事件详情页：留痕行直接重定向到原事件，且不提供「重新派发 / A2A 重做」；
 *   4. 后端：留痕不进节点状态聚合、三类留痕都能定位原事件（event_seq 或
 *      task_id 反查）、两个路由共用同一回填入口。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '../..');
const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');
const KERNEL = read('src/kernel/system_trace_events.py'); // 清单唯一口径

const ISSUES = read('src/api/frontend/app/src/views/IssuesView.vue');
const EVENT = read('src/api/frontend/app/src/views/EventView.vue');
const zhTasks = JSON.parse(read('src/api/frontend/shell/locales/zh/tasks.json'));
const enTasks = JSON.parse(read('src/api/frontend/shell/locales/en/tasks.json'));
const zhEvents = JSON.parse(read('src/api/frontend/shell/locales/zh/events.json'));
const enEvents = JSON.parse(read('src/api/frontend/shell/locales/en/events.json'));
const PIPELINE_STATUS = read('src/domains/runtime/pipeline_status.py');
const PIPE_ROUTE = read('src/domains/runtime/routes/pipeline.py');
const ISSUES_ROUTE = read('src/domains/runtime/routes/issues.py');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

// ── 1. 判定口径：前端只消费后端字段 ──
function extractPredicate(src, label) {
  const fnMatch =
    src.match(/function isSystemTraceEvent\(e\) \{[\s\S]*?\n\}/) ||
    src.match(/function isTraceRow\(d\) \{[\s\S]*?\n\}/);
  assert.ok(fnMatch, label + ' 缺少留痕判定（isSystemTraceEvent / isTraceRow）');
  const body = fnMatch[0].replace(/function isTraceRow\(d\)/, 'function isSystemTraceEvent(d)');
  const code = body + '\nreturn isSystemTraceEvent;';
  return vm.runInNewContext('(function () {\n' + code + '\n})()');
}

const isTraceIssues = extractPredicate(ISSUES, 'IssuesView.vue');
const isTraceEvent = extractPredicate(EVENT, 'EventView.vue');

check('系统留痕由后端 is_trace 标记判定', () => {
  ['retry', 'stalled', 'blocked', 'disposal'].forEach((k) => {
    assert.strictEqual(isTraceIssues({ is_trace: true, trace_kind: k }), true, k);
    assert.strictEqual(isTraceEvent({ is_trace: true, trace_kind: k }), true, k);
  });
});

check('前端不再按 event_type 自行推断留痕（口径唯一）', () => {
  ['runtime_retry', 'runtime_stalled', 'runtime_blocked', 'runtime_disposal'].forEach((t) => {
    assert.strictEqual(isTraceIssues({ event_type: t, actor: 'grape-runtime' }), false, t);
    assert.strictEqual(isTraceEvent({ event_type: t, source: 'system' }), false, t);
  });
  assert.strictEqual(isTraceIssues(null), false);
  assert.strictEqual(isTraceEvent({}), false);
});

check('两个视图都不再维护本地事件类型表', () => {
  assert.ok(!/TRACE_EVENT_TYPES/.test(ISSUES), 'IssuesView 仍有本地事件类型表');
  assert.ok(!/TRACE_EVENT_TYPES/.test(EVENT), 'EventView 仍有本地事件类型表');
});

// ── 2. 需求时间线折叠 ──
check('时间线折叠留痕行并给原事件补徽标', () => {
  assert.ok(/_visibleSeq\[String\(e\.seq\)\]/.test(ISSUES), '缺少可见事件索引');
  assert.ok(/if \(origin && _visibleSeq\[origin\]\) return/.test(ISSUES), '缺少折叠早退');
  assert.ok(/_rows\.push\(\{ e: e, trace: true \}\)/.test(ISSUES), '缺少无法归属时的降级行');
  assert.ok(/isk-retry-badge/.test(ISSUES), '缺少原事件行的留痕徽标');
  assert.ok(/const evSeq = isTrace\s*\n?\s*\? e\.origin_event_seq/.test(ISSUES), '留痕行必须跳到原事件 seq');
});

check('徽标按 trace_marks 里的种类分别计数（不再一律「已重派」）', () => {
  const fn = ISSUES.slice(ISSUES.indexOf('function traceBadges(e)'));
  const head = fn.slice(0, fn.indexOf('\n}') + 2);
  assert.ok(/e\.trace_marks/.test(head), '徽标未消费 trace_marks');
  ['retry', 'stalled', 'blocked'].forEach((k) => {
    assert.ok(head.indexOf("'" + k + "'") !== -1, '徽标漏了 ' + k + ' 种类');
  });
  const label = ISSUES.slice(ISSUES.indexOf('function traceKindLabel(kind)'));
  const lhead = label.slice(0, label.indexOf('\n}') + 2);
  ['stalled', 'blocked'].forEach((k) => {
    assert.ok(lhead.indexOf("kind === '" + k + "'") !== -1, '文案未区分 ' + k);
  });
  assert.ok(/return t\(\s*'retry_badge'\s*\)/.test(lhead), '重派文案缺失（默认分支）');
});

check('时间线折叠后不再用 events.length 判定行尾竖线', () => {
  const seg = ISSUES.slice(ISSUES.indexOf('系统留痕行折叠'), ISSUES.indexOf("html += '</div>'\n  }\n  html += '</div>'"));
  assert.ok(/const isLast = i === _rows\.length - 1/.test(seg), '行尾判定必须基于折叠后的行数');
  assert.ok(!/i === events\.length - 1/.test(seg), '仍在使用未折叠的事件数');
});

// ── 3. 事件详情页：留痕页直接重定向到原事件 ──
check('留痕事件页重定向到原事件（不渲染空页）', () => {
  assert.ok(/function redirectIfTrace\(d\)/.test(EVENT), '缺少 redirectIfTrace');
  const fn = EVENT.slice(EVENT.indexOf('function redirectIfTrace(d)'));
  assert.ok(/navEvent\(origin\)/.test(fn.slice(0, 400)), '未跳转到原事件');
  assert.ok(/String\(origin\) === String\(\(d && d\.seq\)/.test(fn.slice(0, 400)), '缺少自跳保护');
  const nav = EVENT.slice(EVENT.indexOf("G.API.get('/events/detail/' + seq)"));
  assert.ok(/if \(redirectIfTrace\(d\)\) return/.test(nav.slice(0, 400)), 'navEvent 未重定向');
  const apply = EVENT.slice(EVENT.indexOf('G.window.__eventViewApply = function (d)'));
  assert.ok(/if \(redirectIfTrace\(d\)\) return/.test(apply.slice(0, 300)), '__eventViewApply 未重定向');
  const mount = EVENT.slice(EVENT.indexOf('onMounted(function () {'));
  assert.ok(/if \(redirectIfTrace\(data\.value\)\) return/.test(mount.slice(0, 900)), '首次挂载未重定向');
  assert.ok(!/ev__tracebanner/.test(EVENT), '不应再有留痕说明条（直接跳走）');
});

check('留痕行的原事件 seq 只取后端解析结果', () => {
  const fn = EVENT.slice(EVENT.indexOf('function traceOriginSeq(d)'));
  const head = fn.slice(0, fn.indexOf('\n}') + 2);
  assert.ok(/d\.origin_event_seq/.test(head), '未消费 origin_event_seq');
  assert.ok(!/payload/.test(head), '又在本地解析 payload（stalled/blocked 会解析不到）');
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
  ['retry_badge', 'stalled_badge', 'blocked_badge'].forEach((k) => {
    assert.ok(zhTasks[k], 'zh tasks.json 缺 ' + k);
    assert.ok(enTasks[k], 'en tasks.json 缺 ' + k);
  });
  ['trace_no_engine'].forEach((k) => {
    assert.ok(zhEvents[k], 'zh events.json 缺 ' + k);
    assert.ok(enEvents[k], 'en events.json 缺 ' + k);
  });
  ['trace_record_banner', 'trace_goto_origin'].forEach((k) => {
    assert.ok(!zhEvents[k], 'zh events.json 不应再有 ' + k);
    assert.ok(!enEvents[k], 'en events.json 不应再有 ' + k);
  });
});

// ── 5. 后端契约 ──
check('节点状态聚合排除系统留痕事件', () => {
  // 清单与判定本体在 kernel（唯一口径），业务层只引用
  assert.ok(/SYSTEM_TRACE_EVENT_TYPES = \("runtime_retry", "runtime_stalled", "runtime_blocked", "runtime_disposal"\)/.test(KERNEL));
  assert.ok(/def is_system_trace_event\(/.test(KERNEL));
  assert.ok(/from src\.kernel\.system_trace_events import/.test(PIPELINE_STATUS), '未从 kernel 引用口径');
  const agg = PIPELINE_STATUS.slice(PIPELINE_STATUS.indexOf('events_by_agent = {}'));
  assert.ok(/and not is_system_trace_event\(e\)/.test(agg.slice(0, 900)), '节点聚合仍会吃留痕行');
});

check('后端下发 is_trace / trace_kind / trace_marks', () => {
  assert.ok(/def attach_trace_origins\(/.test(PIPELINE_STATUS), 'pipeline_status 缺统一回填入口');
  ['is_trace', 'trace_kind', 'trace_marks', 'origin_event_seq', 'retry_count'].forEach((f) => {
    assert.ok(new RegExp('\\b' + f + '\\b').test(PIPELINE_STATUS), '未下发 ' + f);
  });
  assert.ok(/TRACE_KIND_BY_EVENT_TYPE = \{/.test(KERNEL), '缺少留痕种类单一来源');
});

check('stalled/blocked 能按 task_id 反查原事件', () => {
  assert.ok(/def trace_origin_resolver\(/.test(PIPELINE_STATUS), '缺少统一解析器工厂');
  assert.ok(/FROM agent_tasks WHERE id IN/.test(PIPELINE_STATUS), '缺少 task_id 反查');
  const issue = ISSUES_ROUTE.slice(ISSUES_ROUTE.indexOf('def get_issue_pipeline_by_id('));
  const body = issue.slice(0, issue.indexOf('\ndef ', 10));
  assert.ok(/attach_trace_origins_for\(/.test(body), '详情页路由未回填 origin_event_seq');
  const pipe = PIPE_ROUTE.slice(PIPE_ROUTE.indexOf('def _attach_trace_origins('));
  assert.ok(/attach_trace_origins_for\(/.test(pipe.slice(0, 2000)), 'pipeline 路由未接统一装配入口');
});

check('补查只抢一次锁且 cursor 显式关闭', () => {
  const body = PIPELINE_STATUS.slice(PIPELINE_STATUS.indexOf('def trace_origin_resolver('),
                                     PIPELINE_STATUS.indexOf('def _resolve_origins('));
  assert.strictEqual((body.match(/with db_lock:/g) || []).length, 1,
    '两次补查必须在同一把锁里完成（CS7-02）');
  assert.ok(/finally:\s*\n\s*c\.close\(\)/.test(body), '补查 cursor 未在 finally 关闭');
});

check('响应行的 payload 投影不被改写（对外契约不变）', () => {
  const body = PIPELINE_STATUS.slice(PIPELINE_STATUS.indexOf('def attach_trace_origins('),
                                     PIPELINE_STATUS.indexOf('def is_dedup_leftover_event('));
  assert.ok(!/\[["']payload["']\]\s*=/.test(body), 'resolver 仍在写回 events[].payload');
});

check('补查 SQL 只在 pipeline_status 里有一份', () => {
  const issue = ISSUES_ROUTE.slice(ISSUES_ROUTE.indexOf('def get_issue_pipeline_by_id('));
  const body = issue.slice(0, issue.indexOf('\ndef ', 10));
  assert.ok(!/SELECT seq, payload FROM events/.test(body), '详情页路由仍有重复补查 SQL');
  assert.ok(!/SELECT seq, payload FROM events/.test(PIPE_ROUTE), 'pipeline 路由仍有重复补查 SQL');
});

check('回填函数不再有未使用的 repo_keys 参数', () => {
  assert.ok(/def _attach_trace_origins\(db, db_lock, events\)/.test(PIPE_ROUTE), '签名仍带 repo_keys');
  assert.ok(/_attach_trace_origins\(db, db_lock, events\)/.test(PIPE_ROUTE), '调用点仍传 repo_keys');
});

console.log('\n' + passed + '/' + passed + ' passed');