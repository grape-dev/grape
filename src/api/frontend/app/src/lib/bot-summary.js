
export function botSummary(platform, tr) {
  const rows = (platform && platform.bot_accounts) || []
  const active = rows.filter((b) => (b && b.status ? b.status : 'active') === 'active')
  if (!active.length) {
    return rows.length ? tr('page.bots_all_inactive') : tr('page.bots_none_short')
  }
  const def = active.find((b) => b.is_default)
  return tr('page.col_bots') + ' ' + active.length + (def ? ' · ' + tr('page.bot_default') + ':' + def.username : '')
}
