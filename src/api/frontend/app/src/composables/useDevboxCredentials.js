import { onUnmounted, reactive, ref, watch } from 'vue'
import { apiErrorPayload } from './useAdminApi.js'

export function useDevboxCredentials({ api, app, t, tc, reload, revoke, devboxAutoEnabled }) {
  const dbxExpanded = ref(false)
  const dbxBusy = ref(false)
  const dbxForm = reactive({ name: '', maxSandbox: 10 })
  const dbxResult = ref(null)
  const dbxError = ref(null)
  const DBX_CONSOLE_LABEL = t('devbox.console_label')
  const dbxExisting = ref(null)
  const dbxLlmReady = ref(null)
  const dbxStatusBusy = ref(false)
  const dbxPoolOk = ref(null)
  const dbxInstall = ref(null)
  let dbxInstallTimer = null

  function loadDevboxStatus() {
    if (dbxStatusBusy.value) return
    dbxStatusBusy.value = true
    api()
      .get('/devbox/credentials/status')
      .then(function (d) {
        dbxExisting.value = d && d.exists ? d.credential || null : null
        dbxPoolOk.value = d ? !!d.auto_install_available : null
      })
      .catch(function () {
        dbxExisting.value = null
      })
      .finally(function () {
        dbxStatusBusy.value = false
      })
  }

  function checkDbxLlmReady() {
    dbxLlmReady.value = null
    api()
      .get('/settings/llm-credentials')
      .then(function (d) {
        dbxLlmReady.value = ((d && d.credentials) || []).some(function (r) {
          return r.enabled
        })
      })
      .catch(function () {
        dbxLlmReady.value = null
      })
  }

  watch(dbxExpanded, function (open) {
    if (open && !dbxResult.value && !dbxInstall.value) loadDevboxStatus()
    if (open) checkDbxLlmReady()
    if (!open) stopDbxInstallPoll()
  })

  function startDbxInstallPoll(inst) {
    dbxInstall.value = {
      status: 'pending',
      host_name: (inst && inst.host_name) || '',
      device_name: '',
      credential_name: '',
      failure_reason: '',
      log_excerpt: '',
    }
    pollDbxInstallOnce()
    dbxInstallTimer = setInterval(pollDbxInstallOnce, 5000)
  }

  function pollDbxInstallOnce() {
    api()
      .get('/devbox/credentials/install-status')
      .then(function (d) {
        const r = d && d.record
        if (!r) return
        dbxInstall.value.status = r.status || 'pending'
        dbxInstall.value.host_name = r.host_name || dbxInstall.value.host_name
        dbxInstall.value.device_name = r.device_name || ''
        dbxInstall.value.credential_name = r.credential_name || ''
        dbxInstall.value.failure_reason = r.failure_reason || ''
        dbxInstall.value.log_excerpt = r.log_excerpt || ''
        if (r.status === 'succeeded' || r.status === 'failed' || r.status === 'aborted') {
          stopDbxInstallPoll()
          if (r.status === 'succeeded') {
            app().showToast(
              t('devbox.install_succeeded', {
                name: r.credential_name || (dbxResult.value && dbxResult.value.name) || '—',
              }),
            )
            reload()
          }
        }
      })
      .catch(function () {
      })
  }

  function stopDbxInstallPoll(clearView) {
    if (dbxInstallTimer) {
      clearInterval(dbxInstallTimer)
      dbxInstallTimer = null
    }
    if (clearView) dbxInstall.value = null
  }

  watch(
    devboxAutoEnabled,
    function (on) {
      if (on) checkDbxLlmReady()
    },
    { immediate: true },
  )

  function doDevboxAutoCreate() {
    if (dbxBusy.value) return
    dbxBusy.value = true
    dbxError.value = null
    api()
      .post('/devbox/credentials', {
        name: dbxForm.name,
        scope: 'user',
        repo_key: '',
        max_sandboxes:
          dbxForm.maxSandbox >= 1 && dbxForm.maxSandbox <= 20 ? dbxForm.maxSandbox : 10,
      })
      .then(function (d) {
        const inst = (d && d.install) || {}
        if (inst.queued) {
          dbxExisting.value = {
            id: d.id,
            name: d.name,
            scope: d.scope,
            relay_key_name: d.relay_key_name || '',
          }
          app().showToast(t('credential.toast_generated'))
          reload()
          startDbxInstallPoll(inst)
          return
        }
        let serverUrl = globalThis.window.location.origin
        try {
          const cached = JSON.parse(globalThis.localStorage.getItem('grape_server_base') || 'null')
          if (cached && cached.url && Date.now() - (cached.ts || 0) < 300000) serverUrl = cached.url
        } catch (e) {
        }
        const renderDbx = function () {
          const token = d.token || ''
          dbxResult.value = {
            name: d.name,
            scope: d.scope,
            token: token,
            relay_key_name: d.relay_key_name || '',
            oneCmd:
              'curl -fsSL ' +
              serverUrl +
              '/api/runtime/install | bash -s -- --token ' +
              token +
              ' --server ' +
              serverUrl,
          }
          dbxExisting.value = {
            id: d.id,
            name: d.name,
            scope: d.scope,
            relay_key_name: d.relay_key_name || '',
          }
          app().showToast(t('credential.toast_generated'))
          reload()
        }
        if (serverUrl !== globalThis.window.location.origin) {
          renderDbx()
          return
        }
        api()
          .get('/health')
          .then(function (h) {
            const base = (h && h.server_base_url) || ''
            if (base) {
              serverUrl = base
              try {
                globalThis.localStorage.setItem(
                  'grape_server_base',
                  JSON.stringify({ url: base, ts: Date.now() }),
                )
              } catch (e) {
              }
            }
          })
          .catch(function () {})
          .then(renderDbx)
      })
      .catch(function (e) {
        dbxError.value = apiErrorPayload(e, tc('request_failed_plain'))
      })
      .finally(function () {
        dbxBusy.value = false
      })
  }

  function dbxValidationState(cred) {
    const st = String((cred && cred.validation_status) || '').toLowerCase()
    const eff = String((cred && cred.validation_effective_state) || '').toLowerCase()
    if (eff === 'blocked_invalid_credential') return 'invalid'
    if (eff === 'blocked_pending_validation') return 'pending'
    if (st === 'valid' || st === 'invalid' || st === 'validating' || st === 'pending') return st
    return 'unknown'
  }

  function dbxValidationLabel(cred) {
    const st = dbxValidationState(cred)
    if (st === 'valid') return t('devbox.validation_valid')
    if (st === 'invalid') return t('devbox.validation_invalid')
    if (st === 'validating') return t('devbox.validation_validating')
    return t('devbox.validation_pending')
  }

  function doDevboxRevalidate() {
    if (dbxBusy.value) return
    dbxBusy.value = true
    dbxError.value = null
    api()
      .post('/devbox/credentials/revalidate', {})
      .then(function (d) {
        app().showToast(
          d && d.reissued
            ? t('devbox.revalidate_reissued')
            : t('devbox.revalidate_queued'),
        )
        loadDevboxStatus()
        reload()
      })
      .catch(function (e) {
        dbxError.value = apiErrorPayload(e, tc('request_failed_plain'))
      })
      .finally(function () {
        dbxBusy.value = false
      })
  }

  function doDevboxRegenerateAfterRevoke() {
    if (dbxBusy.value) return
    const cid = Number((dbxExisting.value && dbxExisting.value.id) || 0)
    if (!cid) return
    revoke(cid)
  }

  onUnmounted(function () {
    stopDbxInstallPoll()
  })

  return {
    dbxExpanded,
    dbxBusy,
    dbxForm,
    dbxResult,
    dbxError,
    DBX_CONSOLE_LABEL,
    dbxExisting,
    dbxLlmReady,
    dbxStatusBusy,
    dbxPoolOk,
    dbxInstall,
    loadDevboxStatus,
    checkDbxLlmReady,
    startDbxInstallPoll,
    stopDbxInstallPoll,
    doDevboxAutoCreate,
    dbxValidationState,
    dbxValidationLabel,
    doDevboxRevalidate,
    doDevboxRegenerateAfterRevoke,
  }
}