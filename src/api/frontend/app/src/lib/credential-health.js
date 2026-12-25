// 推送凭据健康词表（Issue #6677）——前端唯一来源。
//
// 后端 `push_credential_health` 的取值域与 `host_status` 的两态由
// `src/domains/mgmt/user/credential_health.py` 固定；三处视图（Repos / Settings /
// Dashboard）此前各自硬编码 'expired' / 'denied' / 'expiring_soon'，任何一处漏改都会
// 让同一个凭据在不同页面显示成相反结论。这里收成常量，视图只引用不写字面量。
export const PUSH_HEALTH = {
  VALID: 'valid',
  EXPIRED: 'expired',
  DENIED: 'denied',
  EXPIRING_SOON: 'expiring_soon',
  UNKNOWN: 'unknown',
}

// host_status 里由凭据健康投影出来的两态（后端 _HOST_STATUS）
export const CREDENTIAL_HOST_STATUS = {
  EXPIRED: 'credential_expired',
  DENIED: 'credential_denied',
  MISSING: 'credential_missing',
  // 托管流程未收尾的两种 host_status（后端 partial / webhook 待建）：
  // 「未托管」徽标 + 「加入并托管」按钮上要提示"继续而非重来"。
  PARTIAL: 'partial',
  WEBHOOK_PENDING: 'webhook_pending',
  // Issue #7037：GitHub 无托管人时建 hook 必然失败，后端落终态需管理员授权。
  ADMIN_REQUIRED: 'admin_required',
}

// 视为「需要补绑」的实测失效态（expiring_soon 只是提示，不算失效）
export const BROKEN_PUSH_HEALTH = [PUSH_HEALTH.EXPIRED, PUSH_HEALTH.DENIED]
