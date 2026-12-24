
export function boardFrameKey(parts) {
  return (parts || []).map((p) => (p === null || p === undefined ? '' : String(p))).join('|')
}

export function createBoardRound(cursorKeys) {
  return {
    pending: (cursorKeys || []).length,
    failed: false,
    error: null,
    aborted: false,
    items: {},
  }
}

export function settleBoardRound(round) {
  if (!round) return false
  round.pending -= 1
  return round.pending <= 0
}

export function aggregateBoardTasks(lists) {
  const byId = Object.create(null)
  const list = []
  ;(lists || []).forEach((items) => {
    ;(items || []).forEach((t) => {
      if (!t || t.id === undefined || t.id === null) return
      if (byId[t.id]) Object.assign(byId[t.id], t)
      else {
        byId[t.id] = t
        list.push(t)
      }
    })
  })
  return { list, byId }
}

export function decideBoardRound(round, opts) {
  const o = opts || {}
  if (!round || round.aborted) return { action: 'drop', reason: 'aborted' }
  if (!o.inBoardView) return { action: 'drop', reason: 'left_view' }
  if (round.failed) {
    return o.hasOldFrame
      ? { action: 'keep', reason: 'failed' }
      : { action: 'error', reason: 'failed_no_frame' }
  }
  return { action: 'commit', reason: '' }
}
