
<template>
  <div class="cred-row">
    <div class="cred-main">
      <div class="cred-name">
        <span v-html="icon"></span>
        <span class="ac__name">{{ label }}</span>
        <span
          class="cred-badge"
          :class="badge.cls"
          :title="badge.title"
          >{{ badge.text }}</span
        >
      </div>
      <div v-if="!hasPat && (patBroken || tokenSource === 'oauth')" class="cred-sub">
        {{ patBroken ? t('pat_broken_desc') : t('pat_oauth_desc') }}
      </div>
      <div v-if="expiresNote" class="cred-sub" :class="(expiresState === 'expired' || expiresState === 'soon') ? 'cred-sub--danger' : ''">
        {{ expiresNote }}
      </div>
    </div>
    <div class="cred-btns">
      <button class="bt bt-s bt-p" @click="emit('configure', platform.provider)">
        {{ hasPat || patBroken ? t('pat_btn_reconfigure') : t('pat_btn_configure') }}
      </button>
      <button v-if="hasPat" class="bt bt-s bt-o" :title="t('pat_btn_clear_title')" @click="emit('clear', platform.provider)">
        {{ t('pat_btn_clear') }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.cred-main {
  flex: 1;
  min-width: 0;
}
.cred-name {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 2px;
}
.cred-name .ac__name {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
}
.cred-badge {
  padding: 2px 6px;
  border-radius: 4px;
  border: 1px solid transparent;
  white-space: nowrap;
  font-size: 10px;
}
.cred-badge--bound {
  background: rgba(52, 199, 89, 0.15);
  color: #34c759;
}
.cred-badge--muted {
  background: var(--bg);
  color: var(--t3);
}
.cred-badge--warn {
  background: color-mix(in srgb, var(--y) 16%, transparent);
  color: var(--y);
}
.cred-badge--oauth {
  background: color-mix(in srgb, var(--a) 14%, transparent);
  color: var(--a);
}
.cred-sub {
  font-size: 11px;
  color: var(--t3);
  line-height: 1.45;
  margin-top: 2px;
}
.cred-sub--danger {
  color: var(--r, #e5484d);
}
.cred-btns {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
  margin-left: auto;
}
</style>

<script setup>
import { computed } from 'vue'

const G = globalThis
const props = defineProps({
  platform: { type: Object, required: true },
  hasPat: { type: Boolean, default: false },
  patBroken: { type: String, default: '' },
  tokenSource: { type: String, default: '' },
  oauthLogin: { type: String, default: '' },
  patExpiresAt: { type: String, default: '' },
  patExpiresState: { type: String, default: '' },
  patExpiresDays: { type: Number, default: null },
})
const emit = defineEmits(['configure', 'clear'])

function t(key, vars) {
  const full = 'app.account.' + key
  const got = G.I18N && G.I18N.t ? G.I18N.t(full, vars) : full
  return got && got !== full ? got : key
}
const badge = computed(function () {
  if (props.hasPat) {
    return { text: t('pat_badge_configured'), title: t('pat_badge_manual_title'), cls: 'cred-badge--bound' }
  }
  if (props.tokenSource === 'oauth') {
    return {
      text: t('pat_badge_oauth'),
      title: t('pat_oauth_desc') + (props.oauthLogin ? '（' + props.oauthLogin + '）' : ''),
      cls: 'cred-badge--oauth',
    }
  }
  if (props.patBroken) {
    return { text: t('pat_badge_broken'), title: t('pat_broken_desc'), cls: 'cred-badge--warn' }
  }
  return { text: t('pat_badge_none'), title: t('pat_badge_none_title'), cls: 'cred-badge--muted' }
})
const expiresNote = computed(function () {
  if (!props.hasPat || !props.patExpiresAt) return ''
  const state = props.patExpiresState || 'unknown'
  if (state === 'expired') {
    return t('pat_expires_expired', { date: props.patExpiresAt })
  }
  if (state === 'soon') {
    return t('pat_expires_soon', { date: props.patExpiresAt, days: props.patExpiresDays })
  }
  if (state === 'ok') {
    return t('pat_expires_ok', { date: props.patExpiresAt })
  }
  return ''
})

const label = computed(function () {
  const l = typeof G.window.platformLabel === 'function' ? G.window.platformLabel(props.platform.provider) : ''
  return l || props.platform.name || props.platform.provider
})
const icon = computed(function () {
  return typeof G.window.platformIcon === 'function'
    ? G.window.platformIcon(props.platform.provider, 18)
    : ''
})
</script>