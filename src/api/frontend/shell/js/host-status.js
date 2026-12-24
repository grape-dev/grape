(function (global) {
  function t(key, fallback) {
    try {
      if (typeof I18N !== 'undefined' && I18N && I18N.t) return I18N.t(key, null, fallback);
    } catch (e) {}
    return fallback;
  }
  function hostMissingLabel(m, compact) {
    if (m === 'bot') return t(compact ? 'common.host_missing_bot_compact' : 'common.host_missing_bot', compact ? 'grape_bot 未加入' : 'grape_bot 未加入项目');
    if (m === 'webhook') return t('common.host_missing_webhook', 'webhook 未创建');
    if (m === 'webhook_url') return t('common.host_missing_webhook_url', '服务公网地址（webhook_url）未配置');
    if (m === 'token') return t('common.host_missing_token', '用户 Token 缺失或已过期');
    return m;
  }
  function hostStatusLabel(hs, compact) {
    var labels = {
      bot_missing: compact
        ? t('common.host_status_bot_missing_compact', 'grape_bot 未加入')
        : t('common.host_status_bot_missing', '该项目 grape_bot 未成功加入项目'),
      webhook_missing: compact
        ? t('common.host_status_webhook_missing_compact', 'webhook 未创建')
        : t('common.host_status_webhook_missing', '项目 webhook 缺失，Grape 无法接收仓库事件'),
      webhook_stale: compact
        ? t('common.host_status_webhook_stale_compact', 'webhook 地址漂移')
        : t('common.host_status_webhook_stale', '项目 webhook 地址已漂移（与实际注册地址不一致），Grape 无法接收仓库事件，需修复托管'),
      webhook_mismatch: compact
        ? t('common.host_status_webhook_mismatch_compact', '验签密钥不一致')
        : t('common.host_status_webhook_mismatch', '项目 webhook 验签密钥与仓库平台不一致，投递会被拒绝，需修复托管'),
      partial: compact
        ? t('common.host_status_partial_compact', '托管部分完成')
        : t('common.host_status_partial', '该项目托管流程未完成，Grape 部分功能不可用'),
      credential_expired: compact
        ? t('common.host_status_credential_expired_compact', '推送凭据已失效')
        : t('common.host_status_credential_expired', '项目推送凭据已被上游拒绝（令牌过期或被撤销），需重新绑定'),
      credential_denied: compact
        ? t('common.host_status_credential_denied_compact', '无该仓写权限')
        : t('common.host_status_credential_denied', '项目推送凭据无权写入该仓库（缺少写权限），需重新授权或加回协作者')
    };
    if (labels[hs]) return labels[hs];
    return hs ? t('common.host_status_fallback', '该项目托管流程未完成，Grape 部分功能不可用') : '';
  }
  global._hostMissingLabel = hostMissingLabel;
  global._hostStatusLabel = hostStatusLabel;
})(typeof window !== 'undefined' ? window : globalThis);
