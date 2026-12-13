// Issue #4707：「AGENT 节点状态」卡片派生纯函数（IssuesView 共用，便于源级单测）。
//
// 背景：卡片原样遍历 `tk.agent_statuses`（`/issues/mine` 字段），而该字段此前由后端
// 按固定 5 个经典 Agent 生成——4 节点场景会多画 SRE、2 节点场景多画 Coding/QA。
// 现在数据源改为 `GET /issues/{id}/pipeline` 的 `nodes`（本 Issue 实际场景节点，
// 与下方「流水线场景」卡同一批对象）；`pipeline.data` 未就绪时按「上一帧节点集合」
// 过滤 `agent_statuses` 兜底——绝不回退固定 5 节点，否则 SRE 又被画回来。

/**
 * node_status（0..5，与 src/api/pipeline_status.py 同码表）→ 语义状态键。
 * 兼容字符串形态（'pending'/'running'/'current'…）；未知值按 pending 容错。
 */
export function agentStatusKey(v) {
  const s = String(v === null || v === undefined ? '' : v).trim()
  switch (s) {
    case '1':
    case 'running':
    case 'current':
      return 'running'
    case '2':
    case 'completed':
      return 'completed'
    case '3':
    case 'failed':
      return 'failed'
    case '4':
    case 'cancelled':
      return 'cancelled'
    case '5':
    case 'skipped':
      return 'skipped'
    case '6':
    case 'failed_passed':
      // Issue #6539: failed earlier but later stages already advanced.
      return 'failed_passed'
    case '0':
    case 'pending':
      return 'pending'
    default:
      return 'pending'
  }
}

function nodeId(n) {
  return String((n && n.id) || '').trim()
}

function nodeTag(n) {
  return String((n && n.tag) || '').trim()
}

function toRow(n, status, seq) {
  const id = nodeId(n)
  const tag = nodeTag(n)
  const name = String((n && n.name) || '').trim()
  return {
    agent: id || tag,
    label: name || id || tag,
    status: status,
    latest_seq: seq === undefined ? null : seq,
  }
}

/**
 * fresh 帧：场景节点（`pipeline.data.nodes`）→ 卡片行。
 * 状态取 `node_status`，跳转序号取 `node.latest_event.seq`（点节点跳事件详情）。
 */
export function rowsFromNodes(nodes) {
  return (nodes || [])
    .filter(function (n) {
      return n && (nodeId(n) || nodeTag(n))
    })
    .map(function (n) {
      const seq = (n.latest_event && n.latest_event.seq) || null
      return toRow(n, agentStatusKey(n.node_status), seq)
    })
}

/**
 * 兜底帧（`pipeline.data` 未就绪 / 刷新在途）：按已知节点集合（上一帧 nodes）过滤
 * `agent_statuses`，按节点顺序输出；状态/序号沿用该字段（比旧帧更新鲜）。
 * 已知节点集合为空 → 返回空数组（调用方据此整卡不渲染）。
 */
export function rowsFromStatuses(nodes, agentStatuses) {
  const list = (nodes || []).filter(function (n) {
    return n && (nodeId(n) || nodeTag(n))
  })
  if (!list.length) return []
  const byAgent = {}
  ;(agentStatuses || []).forEach(function (s) {
    const a = s && s.agent ? String(s.agent).trim() : ''
    if (a && !byAgent[a]) byAgent[a] = s
  })
  const rows = []
  list.forEach(function (n) {
    const id = nodeId(n)
    const tag = nodeTag(n)
    const hit = (id && byAgent[id]) || (tag && byAgent[tag]) || null
    if (!hit) return // 过滤：该节点没有状态行就不画（不臆造节点）
    const seq =
      hit.latest_seq === undefined || hit.latest_seq === null
        ? (n.latest_event && n.latest_event.seq) || null
        : hit.latest_seq
    rows.push(toRow(n, agentStatusKey(hit.status), seq))
  })
  return rows
}