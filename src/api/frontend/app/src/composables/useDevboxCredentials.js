// DevBox 凭据（自动换发 / 校验 / 重新生成）状态与动作。
//
// 从 RuntimesView.vue 抽离：状态（dbx*）、/devbox/credentials/* 调用、校验结论
// 归一与就地错误展示。API 路径与参数、轮询间隔、错误 payload 形状均保持原样。
import { onUnmounted, reactive, ref, watch } from 'vue'
import { apiErrorPayload } from './useAdminApi.js'

export function useDevboxCredentials({ api, app, t, tc, reload, revoke, devboxAutoEnabled }) {
  const dbxExpanded = ref(false)
  const dbxBusy = ref(false)
  const dbxForm = reactive({ name: '', maxSandbox: 10 })
  const dbxResult = ref(null)
  // [12-03] 生成失败就地红字展示（配额满等确定性错误不该用转瞬即逝的 toast）。
  // 结构化：{text, url}——detail.console_url 存在时控制台字样渲染为超链接。
  const dbxError = ref(null)
  const DBX_CONSOLE_LABEL = t('devbox.console_label')
  // [DevBox 已生成态 12-03] 已持有的自动换发凭据（status 端点，无 secret）。
  // 每次展开都重查：吊销可在 Workers 卡发生，此处状态须跟得上。
  const dbxExisting = ref(null)
  // [LLM 凭据来源提示 12-04] 用户是否已配任一启用的 LLM 凭据（引擎专属/common 都算）。
  // null=查询失败不警示（false=黄底警示+去配置链接）。与 SandboxView _checkLlmCredReady 同口径
  // （/settings/llm-credentials credentials.some(enabled)）。
  const dbxLlmReady = ref(null)
  const dbxStatusBusy = ref(false)
  // [二期 12-05] 一键安装：池可用门（null=未知不干预）+ 安装进度轮询态
  // {status, host_name, device_name, failure_reason}，终态停表（spec §三-4）。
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
        // 查询失败不挡表单（生成时服务端 409 闸仍兜底），只降级回生成视图
        dbxExisting.value = null
      })
      .finally(function () {
        dbxStatusBusy.value = false
      })
  }

  function checkDbxLlmReady() {
    // DevBox 凭据固定 scope=user（doDevboxAutoCreate 硬编码），来源即用户级凭据；
    // 系统级 common 兜底不在此提示（属管理员语义，警示口径与 SandboxView 个人级一致）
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
    if (!open) stopDbxInstallPoll() // 折叠即停轮询（后台任务仍在服务端跑，重展开不重启）
  })

  // [二期 12-05] 一键安装轮询：5s 一查，终态（succeeded/failed/aborted）停表；
  // 查询失败静默续轮（网络抖动不该误报失败），组件卸载兜底停表。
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
    // 五源注释：1.来源=devbox 安装状态轮询间隔 2.约束=后端 install-status 端点轻量查询 3.影响=安装进度刷新频率 4.回退=无env覆盖 5.定案=<undecided: 需实测安装时长分布>
    const _dbxPollMs = Number(import.meta.env.VITE_DEVBOX_POLL_INTERVAL_MS) || null  // null=禁用轮询
    if (_dbxPollMs) dbxInstallTimer = setInterval(pollDbxInstallOnce, _dbxPollMs)  // <undecided: pending-values>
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
            reload() // 设备/凭据列表刷新（worker 已注册为设备）
          }
        }
      })
      .catch(function () {
        /* 网络抖动静默续轮 */
      })
  }

  function stopDbxInstallPoll(clearView) {
    if (dbxInstallTimer) {
      clearInterval(dbxInstallTimer)
      dbxInstallTimer = null
    }
    if (clearView) dbxInstall.value = null
  }

  // 卡片可见即预检（折叠态警示不依赖用户先展开）；feature flag 异步落定后触发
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
    dbxError.value = null // 重试前清旧错
    // DevBox 沙箱上限/默认值（五源：1.来源=后端 devbox 凭据约束 2.约束=单用户沙箱数帽
    // F8: PLACEHOLDER → null=功能禁用（env 未设=null=禁用+console.info）
    // 登记 docs/issue-6890/pending-values.md — 不得作为最终默认，仅占位待决策
    const _dbxMax = import.meta.env.VITE_DEVBOX_MAX_SANDBOXES ? Number(import.meta.env.VITE_DEVBOX_MAX_SANDBOXES) : null
    const _dbxDefault = import.meta.env.VITE_DEVBOX_DEFAULT_SANDBOXES ? Number(import.meta.env.VITE_DEVBOX_DEFAULT_SANDBOXES) : null
    api()
      .post('/devbox/credentials', {
        name: dbxForm.name,
        scope: 'user',
        repo_key: '',
        max_sandboxes:
          dbxForm.maxSandbox >= 1 && (_dbxMax === null || dbxForm.maxSandbox <= _dbxMax) ? dbxForm.maxSandbox : (_dbxDefault || 1),
      })
      .then(function (d) {
        // [二期 12-05] 排队成功（有健康安装机领活）→ 进一键安装轮询态，不再展示
        // Token（token 已加密入任务，由安装机领活下发到目标机器，用户全程无感）。
        // 未排队（池满/无机）→ 维持 Token+手动命令形态。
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
        // 一键安装命令 --server 用服务端权威地址（同沙箱凭据 §4.2 逻辑，简版：
        // 缓存 5 分钟优先，未命中问 /health，失败回退 origin）——worker 装在云端机器，
        // origin 可能是 127.0.0.1 不可达。
        let serverUrl = globalThis.window.location.origin
        try {
          const cached = JSON.parse(globalThis.localStorage.getItem('grape_server_base') || 'null')
          if (cached && cached.url && Date.now() - (cached.ts || 0) < 300000) serverUrl = cached.url
        } catch (e) {
          /* 读取缓存失败回退 origin */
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
          // 生成成功即持有凭据：关闭结果态后再展开走「已生成」视图而非表单
          dbxExisting.value = {
            id: d.id,
            name: d.name,
            scope: d.scope,
            relay_key_name: d.relay_key_name || '',
          }
          app().showToast(t('credential.toast_generated'))
          reload() // 刷新凭据/引擎列表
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
                /* 写缓存失败不影响本次命令 */
              }
            }
          })
          .catch(function () {})
          .then(renderDbx)
      })
      .catch(function (e) {
        // [12-03] 失败就地红字展示（表单下方），不再用转瞬即逝的 toast——
        // 配额满/限一枚这类确定性错误，用户需要时间读完并去平台侧处理。
        // detail.console_url（13002 配额错）随文案携带，供超链接渲染。
        dbxError.value = apiErrorPayload(e, tc('request_failed_plain'))
      })
      .finally(function () {
        dbxBusy.value = false
      })
  }

  // [凭据探测 12-22] 已有 appkey 的校验结论 → 归一状态（P1-5）：
  // - effective_state 的 blocked_* 优先（派发闸的真实结论是它，不是历史 status）；
  // - unknown（历史空态/未登记）单独成态，绝不回落成「可用」；
  // - 只有显式 valid 才展示可用。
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
    // pending / unknown 都只能显示「待探测（Worker 未回报）」——不能显示「可用」。
    return t('devbox.validation_pending')
  }

  // [凭据探测 12-22] 用户自助重新校验：personal/repo 探测为 invalid 时，服务端
  // 会先回收旧 relay Key 再换发（不需要用户填任何 API key）；无 AK/SK → aksk_missing。
  // 这里只负责触发与就地错误展示，状态由 /devbox/credentials/status 回读。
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
        // 就地红字：aksk_missing 指向 General Settings；reissue_requires_revoke/
        // 配额满带控制台链接（console_url）——避免转瞬即逝的 toast。
        dbxError.value = apiErrorPayload(e, tc('request_failed_plain'))
      })
      .finally(function () {
        dbxBusy.value = false
      })
  }

  // [P1-5] invalid 的「重新生成」入口：DevBox 每用户限一枚，必须先吊销旧凭据。
  // 复用统一吊销确认/409 强制路径；吊销成功后 doRevokeCredential 会清掉本卡
  // 的已生成态并回到生成表单。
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