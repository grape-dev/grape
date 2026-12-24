export const PUSH_HEALTH = {
  VALID: 'valid',
  EXPIRED: 'expired',
  DENIED: 'denied',
  EXPIRING_SOON: 'expiring_soon',
  UNKNOWN: 'unknown',
}

export const CREDENTIAL_HOST_STATUS = {
  EXPIRED: 'credential_expired',
  DENIED: 'credential_denied',
  MISSING: 'credential_missing',
  PARTIAL: 'partial',
  WEBHOOK_PENDING: 'webhook_pending',
  ADMIN_REQUIRED: 'admin_required',
}

export const BROKEN_PUSH_HEALTH = [PUSH_HEALTH.EXPIRED, PUSH_HEALTH.DENIED]
