/** Executable role/member admin interactions (Vue-free so tests can import them). */

export function confirmFailureText(e, t, fallbackKey) {
  const detail = e && e.detail
  const msg = detail && typeof detail === 'object'
    ? String(detail.message || detail.error_code || '')
    : String((e && (e.error_code || e.message || e.detail)) || '')
  return msg || t(fallbackKey || 'request_failed')
}

export function guardedConfirmAction(action, { error, notify, t, fallbackKey }) {
  return async function () {
    try {
      await action()
    } catch (e) {
      const msg = confirmFailureText(e, t, fallbackKey)
      if (error && typeof error === 'object') error.value = msg
      if (typeof notify === 'function') notify(msg)
    }
  }
}

export async function saveRoleFlow({
  call, notify, t, roleCode, orgId, picked, previewRoleResult, roleCapCodes, loadOrg,
}) {
  const url = '/authz/roles/' + encodeURIComponent(roleCode.value)
  const capabilities = picked.value.filter((code) => roleCapCodes.has(code))
  await call('PUT', url, { code: roleCode.value, org_id: orgId.value, selector: null, capabilities: capabilities })
  if (typeof notify === 'function') notify(t('role_saved', { code: roleCode.value }))
  picked.value = []
  previewRoleResult.value = null
  await loadOrg()
}

export function removeRoleFlow({
  code, orgId, call, loadOrg, error, notify, t, showConfirm,
}) {
  showConfirm(
    t('confirm_delete_role', { code: code }),
    guardedConfirmAction(async function () {
      let failed = ''
      try {
        await call('DEL', '/authz/roles/' + encodeURIComponent(code) + '?org_id=' + encodeURIComponent(orgId))
      } catch (e) {
        failed = confirmFailureText(e, t, 'delete_failed')
      }
      await loadOrg()
      if (failed) {
        if (error && typeof error === 'object') error.value = failed
        if (typeof notify === 'function') notify(failed)
      }
    }, { error: error, notify: notify, t: t, fallbackKey: 'delete_failed' }),
  )
}

export function changeMemberRoleFlow({
  member, orgId, call, loadOrg, error, notify, t, showConfirm,
}) {
  const next = member.role === 'admin' ? 'member' : 'admin'
  const label = next === 'admin' ? t('admin_role') : t('member_role')
  showConfirm(
    t('confirm_set_role', { name: member.username || member.user_id, label: label }),
    guardedConfirmAction(async function () {
      await call('PATCH', '/orgs/' + encodeURIComponent(orgId) + '/members/' + encodeURIComponent(member.user_id), { role: next })
      if (typeof notify === 'function') notify(t('role_updated', { label: label }))
      await loadOrg()
    }, { error: error, notify: notify, t: t, fallbackKey: 'request_failed' }),
  )
}
