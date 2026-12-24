// Issue #3395：前端功能开关统一读取入口。
// 唯一数据源 = 服务端 shell HTML 注入的 window.__FEATURES__
// （见 src/api/frontend_flags.py）。各视图禁止自行解析 env / cookie。
export function featureFlags() {
  const raw = typeof globalThis !== 'undefined' ? globalThis.__FEATURES__ : null
  return raw && typeof raw === 'object' ? raw : {}
}

export function isFeatureEnabled(name, fallback = true) {
  const value = featureFlags()[name]
  return typeof value === 'boolean' ? value : fallback
}

export function pluginsEnabled() {
  return isFeatureEnabled('plugins', true)
}

function boundedInt(value, fallback, low, high) {
  const n = Number(value)
  if (!Number.isFinite(n)) return fallback
  return Math.max(low, Math.min(high, Math.round(n)))
}

export function uiConfig() {
  const raw = featureFlags().ui
  const ui = raw && typeof raw === 'object' ? raw : {}
  const pageSizeDefault = boundedInt(ui.page_size_default, 12, 1, 200)
  const sizes = Array.isArray(ui.page_sizes)
    ? ui.page_sizes.map(n => boundedInt(n, NaN, 1, 200)).filter(n => Number.isFinite(n))
    : []
  if (!sizes.length) sizes.push(pageSizeDefault)
  return {
    hoverCloseDelayMs: boundedInt(ui.hover_close_delay_ms, 200, 0, 5000),
    dragThresholdPx: boundedInt(ui.drag_threshold_px, 4, 0, 100),
    pageSizeDefault: sizes.includes(pageSizeDefault) ? pageSizeDefault : sizes[0],
    pageSizes: sizes,
  }
}