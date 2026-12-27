/*
 * Issue #7421：失败回执 runtime_blocked 事件详情的状态映射。
 *
 * 运行：node tests/js/test_issue_7421_receipt_status.js
 *
 * 回执是系统留痕（runtime_blocked），自身 status 为 completed —— 只代表留痕
 * 写入完成，不代表执行成功。本守卫锁定以下口径：
 *   1. 失败回执 -> 「执行失败 · 系统留痕」，可定位 failed_event_seq 时给跳转；
 *   2. 挂起回执（unconsumed_hold）-> 「执行挂起 · 系统留痕」，无原事件仍显示；
 *   3. 无 receipt_kind 的 stalled/blocked 是在途留痕，折叠为徽标，不判为回执；
 *   4. failed_event_seq 缺失/等于自身 -> 不可跳转，但仍是失败态；
 *   5. 普通 completed / failed 事件按执行状态映射；
 *   6. receipt_kind=blocked -> 「执行阻塞 · 系统留痕」。
 * 「列表 / 详情 / 流水线 / 看板同口径」由各视图共用
 * lib/event-receipt-status.js 保证（源级断言）。
 */
const assert = require('assert')
const fs = require('fs')
const os = require('os')
const path = require('path')

const ROOT = path.resolve(__dirname, '../..')
const APP = path.join(ROOT, 'src/api/frontend/app/src')
const LIB = path.join(APP, 'lib/event-receipt-status.js')
const EVENT_VIEW = path.join(APP, 'views/EventView.vue')
const ISSUES_VIEW = path.join(APP, 'views/IssuesView.vue')
const AGENT_VIEW = path.join(APP, 'views/AgentView.vue')

let pass = 0
let fail = 0
function ok(cond, name) {
  if (cond) {
    pass++
  } else {
    fail++
    console.error('✗ ' + name)
  }
}

async function main() {
  const tmp = path.join(os.tmpdir(), 'eventReceiptStatus-' + process.pid + '.mjs')
  fs.writeFileSync(tmp, fs.readFileSync(LIB, 'utf8'))
  const mod = await import('file://' + tmp)

  // ---- 1. 失败回执：业务失败优先于留痕 completed ----
  const failed = mod.eventDisplay({
    seq: 103,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    payload: { receipt_kind: 'failed', failed_event_seq: 97 },
  })
  ok(failed.isReceipt === true, '失败回执必须标记为回执态')
  ok(failed.kind === 'failed', '失败回执展示为失败')
  ok(failed.cls === 'tr', '失败回执用失败色')
  ok(failed.labelKey === 'receipt_failed', '失败回执文案走 receipt_failed')
  ok(failed.originSeq === 97 && failed.canJump === true, 'failed_event_seq 可定位时提供跳转')
  ok(mod.receiptKindOf({ is_trace: true, payload: { receipt_kind: 'failed' } }) === 'failed',
    'receipt_kind=failed 可单独读取')

  // ---- 2. 挂起回执：无原事件也仍是挂起，而不是成功 ----
  const held = mod.eventDisplay({
    seq: 104,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    payload: { receipt_kind: 'unconsumed_hold', failed_event_seq: 0 },
  })
  ok(held.kind === 'held' && held.labelKey === 'receipt_held', '挂起回执展示为挂起')
  ok(held.cls === 'ty', '挂起回执用告警色')
  ok(held.canJump === false && held.originSeq === 0, '挂起回执无原事件时不可跳转')

  // ---- 3. 无 receipt_kind 的 stalled/blocked 是在途留痕，不判为回执 ----
  const blocked = mod.eventDisplay({
    seq: 105,
    status: 'running',
    is_trace: true,
    trace_kind: 'blocked',
  })
  ok(blocked.isReceipt === false && blocked.kind === 'running',
    'blocked 在途留痕不判为回执，按运行态展示')
  const stalled = mod.eventDisplay({ seq: 106, status: 'running', is_trace: true, trace_kind: 'stalled' })
  ok(stalled.isReceipt === false && stalled.kind === 'running', 'stalled 在途留痕按运行态展示')
  ok(mod.traceOutcomeKind({ seq: 105, is_trace: true, trace_kind: 'blocked' }) === '',
    'trace_kind=blocked 不作为回执判据')
  ok(mod.traceOutcomeKind({ seq: 106, is_trace: true, trace_kind: 'stalled' }) === '',
    'trace_kind=stalled 不作为回执判据')
  const retry = mod.eventDisplay({ seq: 107, status: 'completed', is_trace: true, trace_kind: 'retry' })
  ok(retry.isReceipt === false && retry.kind === 'success', '重派留痕不判为失败回执')

  // ---- 4. 原事件不可定位：仍显示失败/阻塞 ----
  const failedNoOrigin = mod.eventDisplay({
    seq: 108,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    payload: { receipt_kind: 'failed', failed_event_seq: 0 },
  })
  ok(failedNoOrigin.kind === 'failed', '不可定位时仍显示失败')
  ok(failedNoOrigin.canJump === false, '不可定位时不提供跳转')
  const selfRef = mod.eventDisplay({
    seq: 109,
    status: 'completed',
    is_trace: true,
    payload: { receipt_kind: 'failed', failed_event_seq: 109 },
  })
  ok(selfRef.originSeq === 0 && selfRef.canJump === false, '原事件指向自身时按不可定位处理')

  // ---- 5. 正常事件保持原口径 ----
  const success = mod.eventDisplay({ seq: 110, status: 'completed', event_type: 'agent_execution' })
  ok(success.kind === 'success' && success.isReceipt === false, '正常完成事件仍为成功')
  ok(success.cls === 'tgx' && success.icon === '✅', '正常成功保持成功样式')
  const plainFailed = mod.eventDisplay({ seq: 111, status: 'failed' })
  ok(plainFailed.kind === 'failed' && plainFailed.isReceipt === false, '普通失败事件仍为失败')

  // ---- 6. 真实后端投影形状：列表行/看板行按 receipt_kind 展示结论 ----
  // AgentView 的 recent_events 与需求看板的 pipeline 行都由
  // attach_trace_origins 投影：payload 丢失后用 is_trace/trace_kind/receipt_kind
  // 表达结论，origin_event_seq 由 failed_event_seq 解析得到。
  const agentListRow = mod.eventDisplay({
    seq: 205,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    receipt_kind: 'failed',
    origin_event_seq: 197,
  })
  ok(agentListRow.isReceipt === true && agentListRow.kind === 'failed',
    'Agent 列表行（无 payload，receipt_kind 已投影）不得显示成功')
  ok(agentListRow.originSeq === 197 && agentListRow.canJump === true,
    'Agent 列表行可直接定位 failed_event_seq 原事件')

  const boardRow = mod.eventDisplay({
    seq: 305,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    receipt_kind: 'failed',
    origin_event_seq: 297,
  })
  ok(boardRow.kind === 'failed' && boardRow.labelKey === 'receipt_failed',
    '需求看板回执行展示失败而非「执行阻塞」')
  ok(boardRow.originSeq === 297, '需求看板回执行可跳失败原事件')

  const boardHold = mod.eventDisplay({
    seq: 306,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    receipt_kind: 'unconsumed_hold',
  })
  ok(boardHold.kind === 'held' && boardHold.canJump === false,
    '挂起回执在看板显示挂起，无原事件时不跳转')

  // 未知 receipt_kind 不回落 blocked（否则新回执会被误标「执行阻塞」）
  ok(mod.receiptKindOf({ is_trace: true, receipt_kind: 'future_kind' }) === '',
    '未知 receipt_kind 不回落 blocked')

  // ---- 7. blocked 回执（当前无写入方，契约先行）----
  const blockedReceipt = mod.eventDisplay({
    seq: 120,
    status: 'completed',
    is_trace: true,
    trace_kind: 'blocked',
    receipt_kind: 'blocked',
    origin_event_seq: 115,
  })
  ok(blockedReceipt.isReceipt === true && blockedReceipt.kind === 'blocked',
    'receipt_kind=blocked 展示为执行阻塞')
  ok(blockedReceipt.labelKey === 'receipt_blocked', 'blocked 回执文案走 receipt_blocked')
  ok(blockedReceipt.originSeq === 115 && blockedReceipt.canJump === true,
    'blocked 回执可定位原事件')

  // ---- 视图共用同一映射 ----
  ok(/from '\.\.\/lib\/event-receipt-status\.js'/.test(fs.readFileSync(EVENT_VIEW, 'utf8')),
    'EventView 未引用共享映射')
  ok(/from '\.\.\/lib\/event-receipt-status\.js'/.test(fs.readFileSync(ISSUES_VIEW, 'utf8')),
    'IssuesView 未引用共享映射')
  ok(/from '@\/lib\/event-receipt-status\.js'/.test(fs.readFileSync(AGENT_VIEW, 'utf8')),
    'AgentView 未引用共享映射')
  ok(/if \(traceOutcomeKind\(d\)\) return false/.test(fs.readFileSync(EVENT_VIEW, 'utf8')),
    '回执页不得被留痕重定向吞掉')

  // ---- 文案 zh/en 双包齐备 ----
  for (const lang of ['zh', 'en']) {
    const pack = JSON.parse(
      fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'events.json'), 'utf8')
    )
    for (const key of ['receipt_failed', 'receipt_held', 'receipt_blocked', 'receipt_origin_link'])
      ok(!!pack[key], lang + ' events.json 缺 ' + key)
  }

  console.log('\n' + pass + '/' + (pass + fail) + ' passed')
  if (fail) process.exit(1)
}

main().catch(function (e) {
  console.error(e)
  process.exit(1)
})
