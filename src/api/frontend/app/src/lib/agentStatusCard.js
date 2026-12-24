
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
    if (!hit) return
    const seq =
      hit.latest_seq === undefined || hit.latest_seq === null
        ? (n.latest_event && n.latest_event.seq) || null
        : hit.latest_seq
    rows.push(toRow(n, agentStatusKey(hit.status), seq))
  })
  return rows
}