
export const POLL_INTERVAL_MS = 30000
export const POLL_DEGRADE_INTERVAL_MS = 60000
export const POLL_FAILURE_LIMIT = 3

export function createPollGuardState() {
  return { failures: 0, sessionExpired: false }
}

export function resetPollGuard() {
  return createPollGuardState()
}

export function nextPollAction(state) {
  if (!state) return 'continue'
  if (state.sessionExpired) return 'stop'
  if (state.status === 401 || state.status === '401') return 'stop'
  const failures = Number(state.failures) || 0
  if (failures >= POLL_FAILURE_LIMIT) return 'degrade'
  return 'continue'
}

export function pollIntervalFor(action) {
  return action === 'degrade' ? POLL_DEGRADE_INTERVAL_MS : POLL_INTERVAL_MS
}

export const SESSION_EXPIRED_EVENT = 'grape:session-expired'
export const SESSION_RESTORED_EVENT = 'grape:session-restored'

export const DEGRADE_FACTOR = 3

export function degradeIntervalFor(baseMs, degradeMs) {
  const base = Number(baseMs) || POLL_INTERVAL_MS
  const coded = Number(degradeMs) || 0
  if (coded > base) return coded
  return base * DEGRADE_FACTOR
}

function _noop() {}

export function createSessionPoller(options) {
  const o = options || {}
  const baseIntervalMs = Number(o.intervalMs) || POLL_INTERVAL_MS
  const degradeMs = degradeIntervalFor(baseIntervalMs, o.degradeIntervalMs)
  const tick = typeof o.tick === 'function' ? o.tick : _noop
  const onExpired = typeof o.onSessionExpired === 'function' ? o.onSessionExpired : _noop
  const onRestored = typeof o.onSessionRestored === 'function' ? o.onSessionRestored : _noop
  const win =
    o.window && typeof o.window.addEventListener === 'function'
      ? o.window
      : typeof window !== 'undefined'
        ? window
        : null

  let timer = null
  let failures = 0
  let intervalMs = baseIntervalMs
  let expired = false
  let listening = false
  let disposed = false

  function clearTimer() {
    if (timer !== null) {
      clearInterval(timer)
      timer = null
    }
  }
  function arm() {
    clearTimer()
    if (disposed || expired) return
    timer = setInterval(function () {
      if (disposed || expired) return
      tick()
    }, intervalMs)
  }
  function onExpiredEvent() {
    if (disposed || expired) return
    expired = true
    clearTimer()
    onExpired(null)
  }
  function onRestoredEvent() {
    if (disposed || !expired) return
    expired = false
    failures = 0
    intervalMs = baseIntervalMs
    onRestored()
  }
  function listen() {
    if (listening || disposed || o.subscribe === false || !win) return
    listening = true
    win.addEventListener(SESSION_EXPIRED_EVENT, onExpiredEvent)
    win.addEventListener(SESSION_RESTORED_EVENT, onRestoredEvent)
  }
  function unlisten() {
    if (!listening || !win) return
    listening = false
    win.removeEventListener(SESSION_EXPIRED_EVENT, onExpiredEvent)
    win.removeEventListener(SESSION_RESTORED_EVENT, onRestoredEvent)
  }

  function start() {
    if (disposed) return
    failures = 0
    intervalMs = baseIntervalMs
    expired = false
    listen()
    arm()
  }
  function stop() {
    clearTimer()
  }
  function noteSuccess() {
    failures = 0
    if (intervalMs !== baseIntervalMs) {
      intervalMs = baseIntervalMs
      if (timer !== null) arm()
    }
  }
  function noteError(err) {
    if (disposed || expired) return 'stop'
    failures += 1
    const action = nextPollAction({
      status: err && err.status,
      failures: failures,
      sessionExpired: expired,
    })
    if (action === 'stop') {
      expired = true
      clearTimer()
      onExpired(err)
      return 'stop'
    }
    if (action === 'degrade' && intervalMs !== degradeMs) {
      intervalMs = degradeMs
      if (timer !== null) arm()
    }
    return action
  }
  function dispose() {
    clearTimer()
    unlisten()
    disposed = true
    expired = false
    failures = 0
    intervalMs = baseIntervalMs
  }

  return {
    start: start,
    stop: stop,
    noteSuccess: noteSuccess,
    noteError: noteError,
    dispose: dispose,
    isRunning: function () {
      return timer !== null
    },
    isExpired: function () {
      return expired
    },
    failureCount: function () {
      return failures
    },
    currentInterval: function () {
      return intervalMs
    },
  }
}
