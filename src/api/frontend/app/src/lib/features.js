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
  const templateSizes = Array.isArray(ui.template_page_sizes)
    ? ui.template_page_sizes.filter(n => typeof n === 'number' && Number.isFinite(n))
    : []
  const templateDefaultSize = configuredNumber(ui.template_page_size_default)
  return {
    hoverCloseDelayMs: configuredNumber(ui.hover_close_delay_ms),
    dragThresholdPx: configuredNumber(ui.drag_threshold_px),
    pageSizeDefault: sizes.length ? defaultSize : null,
    pageSizes: sizes,
    templatePageSizeDefault: templateSizes.length ? templateDefaultSize : null,
    templatePageSizes: templateSizes,
  }
}
// PR #4659 B2：Loop「AI 快速编辑」的轮询节奏由服务端 window.__FEATURES__.scene_ai 下发。
// 未配置（占位串）时返回 null → 调用方必须把该能力置灰，不得回落到任何字面量默认值。
export function sceneAiConfig() {
  const raw = featureFlags().scene_ai
  const cfg = raw && typeof raw === 'object' ? raw : {}
  return {
    pollIntervalMs: configuredNumber(cfg.poll_interval_ms),
    pollMaxMs: configuredNumber(cfg.poll_max_ms),
  }
}
export function repoPipelineConfig() {
  const raw = featureFlags().repo_pipeline
  const cfg = raw && typeof raw === 'object' ? raw : {}
  return {
    pollMaxCount: configuredNumber(cfg.poll_max_count),
    pollIntervalMs: configuredNumber(cfg.poll_interval_ms),
    garbageRateAlert: configuredNumber(cfg.garbage_rate_alert),
    garbageRateWarn: configuredNumber(cfg.garbage_rate_warn),
    successRateGood: configuredNumber(cfg.success_rate_good),
    successRateWarn: configuredNumber(cfg.success_rate_warn),
  }
}
