<template>
    <div v-if="installResult" class="gw-modal-mask" @click.self="closeCommand">
      <div class="gw-modal" role="dialog" aria-modal="true" aria-labelledby="gwInstallModalTitle" tabindex="-1">
        <div class="gw-modal-head">
          <h3 id="gwInstallModalTitle">{{ tr('modal_title') }}</h3>
          <button class="gw-modal-x" :aria-label="tr('close')" @click="closeCommand">×</button>
        </div>
        <p class="gw-modal-warn">{{ tr('modal_warn') }}</p>
        <p><b>{{ tr('provider_label') }}:</b><code>{{ installResult.provider_id }}</code></p>
        <p><b>{{ tr('token_label') }}:</b><code class="gw-modal-token">{{ installResult.token }}</code></p>
        <p><b>{{ tr('install_command') }}</b></p>
        <pre>{{ installResult.command }}</pre>
        <div class="gw-modal-actions">
          <button class="btn btn-o btn-sm" @click="copy(installResult.command)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-copy"/></svg>{{ copied ? tr('copied') : tr('copy_command') }}</button>
          <button class="btn btn-sm" @click="closeCommand"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-check"/></svg>{{ tr('saved_close') }}</button>
        </div>
      </div>
    </div>
</template>

<script setup>
defineProps([
  'closeCommand',
  'copied',
  'copy',
  'installResult',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-modal-mask{position:fixed;inset:0;z-index:1000;background:rgba(15,23,42,.55);display:flex;align-items:center;justify-content:center;padding:20px}
.gw-modal{width:min(680px,100%);background:var(--gw-surface);border-radius:14px;box-shadow:0 24px 60px rgba(15,23,42,.35);padding:18px 20px}
.gw-modal-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px}
.gw-modal-head h3{margin:0;font-size:16px}
.gw-modal-x{border:0;background:transparent;font-size:22px;line-height:1;color:var(--gw-muted-2);cursor:pointer}
.gw-modal-warn{background:var(--gw-warn-bg-5);border:1px solid var(--gw-warn-line-2);color:var(--gw-warn-fg-5);border-radius:8px;padding:8px 10px;font-size:12.5px}
.gw-modal-token{display:block;word-break:break-all;background:var(--gw-soft-2);padding:6px 8px;border-radius:6px;font-size:11.5px}
.gw-modal pre{white-space:pre-wrap;word-break:break-all;background:#0f172a;color:#dbeafe;padding:12px;border-radius:8px;font-size:11.5px}
.gw-modal-actions{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
</style>
