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

function configuredNumber(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

export function uiConfig() {
  const raw = featureFlags().ui
  const ui = raw && typeof raw === 'object' ? raw : {}
  const sizes = Array.isArray(ui.page_sizes)
    ? ui.page_sizes.filter(n => typeof n === 'number' && Number.isFinite(n))
    : []
  const defaultSize = configuredNumber(ui.page_size_default)
  return {
    hoverCloseDelayMs: configuredNumber(ui.hover_close_delay_ms),
    dragThresholdPx: configuredNumber(ui.drag_threshold_px),
    pageSizeDefault: sizes.length ? defaultSize : null,
    pageSizes: sizes,
  }
}