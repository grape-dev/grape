export function parseIssueNumber(raw) {
  const text = String(raw == null ? '' : raw)
    .trim()
    .replace(/^#+/, '')
  if (!text || /^pr/i.test(text)) return ''
  const m = text.match(/(\d+)/)
  if (!m) return ''
  return Number(m[1]) > 0 ? m[1] : ''
}

export function eventIssueNumber(data) {
  const d = data || {}
  const direct = parseIssueNumber(d.issue_id)
  if (direct) return direct
  return d.nav_scope === 'issue' ? parseIssueNumber(d.nav_issue_id) : ''
}

export function resolveBackTarget(issueNum, repoKey, taskPresent) {
  const num = String(issueNum == null ? '' : issueNum).replace(/[^0-9]/g, '')
  if (num && String(repoKey == null ? '' : repoKey).trim()) {
    return { action: 'issue', num: num }
  }
  if (taskPresent) return { action: 'task' }
  return { action: 'list' }
}