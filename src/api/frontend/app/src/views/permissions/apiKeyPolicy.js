export const DAY_MS = 86400000

// 数值五源（B2，Issue #8462 / 后端 src/domains/mgmt/routes/settings.py DEFAULT_API_KEY_TTL_DAYS=90）：
// 默认有效期与预设天数与后端签发默认保持一致；30/90/180/365 来自既有 AccountView 有效期选项。
export const API_KEY_DEFAULT_TTL_DAYS = 90
export const API_KEY_TTL_PRESET_DAYS = ['30', '90', '180', '365']

// 数值五源（B2，Issue #8462）：临期提醒阈值 7 天沿用既有 API Key 列表的「即将过期」口径；
// <undecided: 需要产品确认临期阈值，当前与旧版一致>。
export const API_KEY_EXPIRING_SOON_DAYS = 7
export const API_KEY_EXPIRING_SOON_MS = API_KEY_EXPIRING_SOON_DAYS * DAY_MS