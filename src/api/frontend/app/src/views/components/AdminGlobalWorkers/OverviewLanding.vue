<template>
      <section class="gw-card gw-landing" data-testid="gw-landing">
        <div class="gw-head">
          <div>
            <h2>{{ tr('overview_title') }}</h2>
            <p class="gw-sub">{{ tr('overview_sub') }}</p>
          </div>
        </div>
        <div v-if="authError" class="gw-error-state" role="alert" data-testid="gw-landing-auth-error">
          <b>{{ tr('auth_expired_title') }}</b>
          <p>{{ tr('auth_expired_hint') }} ({{ authError }})</p>
          <button class="btn btn-o btn-sm" @click="relogin">{{ tr('relogin') }}</button>
        </div>
        <div v-else-if="loading" class="gw-list-mask is-inline" role="status" aria-live="polite">
          <span class="gw-loader"></span>{{ tr('overview_loading') }}
        </div>
        <div v-else-if="loadError" class="gw-error-state" role="alert" data-testid="gw-landing-error">
          <b>{{ tr('overview_error_title') }}</b>
          <p>{{ loadError }}</p>
          <button v-if="retryList" class="btn btn-o btn-sm" @click="retryList">{{ tr('retry') }}</button>
        </div>
        <template v-else>
        <div class="gw-landing-stats">
          <button type="button" class="gw-landing-stat" @click="switchTab('providers')">
            <b>{{ providers.length }}</b>
            <span>{{ tr('overview_providers') }}</span>
          </button>
          <button type="button" class="gw-landing-stat" @click="switchTab('workers')">
            <b>{{ workers.length }}</b>
            <span>{{ tr('overview_workers') }}</span>
          </button>
          <button type="button" class="gw-landing-stat" @click="switchTab('workers')">
            <b>{{ onlineWorkers.length }}</b>
            <span>{{ tr('overview_online_workers') }}</span>
          </button>
        </div>
        <div class="gw-landing-actions">
          <button class="btn btn-o btn-sm" @click="switchTab('providers')">
            <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-cloud"/></svg>{{ tr('overview_open_providers') }}
          </button>
          <button class="btn btn-o btn-sm" @click="switchTab('workers')">
            <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-worker"/></svg>{{ tr('overview_open_workers') }}
          </button>
        </div>
        </template>
      </section>
</template>

<script setup>
defineProps([
  'authError',
  'loadError',
  'loading',
  'onlineWorkers',
  'providers',
  'relogin',
  'retryList',
  'switchTab',
  'workers',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
/* /admin/global-workers overview landing */
.gw-landing{display:flex;flex-direction:column;gap:16px}
.gw-landing-stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.gw-landing-stat{display:flex;flex-direction:column;align-items:flex-start;gap:2px;padding:14px 16px;border:1px solid var(--gw-line-3);border-radius:12px;background:var(--gw-soft);color:var(--gw-ink-2);text-align:left;cursor:pointer}
.gw-landing-stat:hover{border-color:var(--gw-blue-line-2);background:var(--gw-soft-hover)}
.gw-landing-stat b{font-size:22px;line-height:1.1;color:var(--gw-strong);font-variant-numeric:tabular-nums}
.gw-landing-stat span{font-size:11.5px;color:var(--gw-muted-2)}
.gw-landing-actions{display:flex;gap:8px;flex-wrap:wrap}
.gw-list-mask.is-inline{position:static;padding:16px;border:1px solid var(--gw-line-3);border-radius:12px}
</style>
