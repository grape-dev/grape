<template>
    <Teleport to="body">
      <div v-if="rowMenu.open && rowMenu.item" :ref="setRowMenuEl" class="gw-pop" :class="{ 'is-measuring': !rowMenu.ready }" :style="{ left: rowMenu.x + 'px', top: rowMenu.y + 'px' }" @click="closeRowMenu">
        <template v-if="rowMenu.kind === 'provider'">
          <button class="btn btn-o btn-sm" :disabled="!providerActionReady(rowMenu.item)" :title="providerActionTip(rowMenu.item)" @click="openSandboxes(rowMenu.item)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-box"/></svg>{{ tr('view_sandboxes') }}</button>
          <button class="btn btn-o btn-sm" @click="openEditProvider(rowMenu.item)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-edit"/></svg>{{ tr('action_edit') }}</button>
          <button class="btn btn-o btn-sm" @click="attachTo(rowMenu.item)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-plug"/></svg>{{ tr('attach_worker') }}</button>
          <button class="btn btn-o btn-sm gw-danger" @click="deleteProvider(rowMenu.item)"
                    :disabled="busy"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-trash"/></svg>{{ tr('action_delete') }}</button>
        </template>
        <template v-else>
          <button class="btn btn-o btn-sm" :disabled="!providerActionReady(providerOfWorker(rowMenu.item))" :title="providerActionTip(providerOfWorker(rowMenu.item))" @click="openWorkerSandboxes(rowMenu.item)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-box"/></svg>{{ tr('view_sandboxes') }}</button>
          <button class="btn btn-o btn-sm" :disabled="busy || workerLocked(rowMenu.item) || rowMenu.item.status !== 'active'"
                  :title="rowMenu.item.status !== 'active' ? tr('need_enable') : ''" @click="reissue(rowMenu.item)">
            <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-refresh"/></svg>{{ workerBusy(rowMenu.item, 'reissue') ? tr('busy_reissue') : tr('action_reissue') }}
          </button>
          <button v-if="rowMenu.item.status === 'disabled'" class="btn btn-o btn-sm" :disabled="busy || workerLocked(rowMenu.item)" @click="enableWorker(rowMenu.item)">
            <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-enable"/></svg>{{ workerBusy(rowMenu.item, 'enable') ? tr('busy_enable') : tr('action_enable') }}
          </button>
          <button v-else class="btn btn-o btn-sm" :disabled="busy || workerLocked(rowMenu.item)" @click="disableWorker(rowMenu.item)">
            <svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-disable"/></svg>{{ workerBusy(rowMenu.item, 'disable') ? tr('busy_disable') : tr('action_disable') }}
          </button>
          <button class="btn btn-o btn-sm" :disabled="busy || workerLocked(rowMenu.item)" @click="resetDevice(rowMenu.item)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-reset"/></svg>{{ tr('action_reset') }}</button>
          <button class="btn btn-o btn-sm gw-danger" :disabled="busy || workerLocked(rowMenu.item)" @click="revokeWorker(rowMenu.item)"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-revoke"/></svg>{{ tr('action_revoke') }}</button>
        </template>
      </div>
    </Teleport>
</template>

<script setup>
defineProps([
  'attachTo',
  'busy',
  'closeRowMenu',
  'deleteProvider',
  'disableWorker',
  'enableWorker',
  'openEditProvider',
  'openSandboxes',
  'openWorkerSandboxes',
  'providerActionReady',
  'providerActionTip',
  'providerOfWorker',
  'reissue',
  'resetDevice',
  'revokeWorker',
  'rowMenu',
  'setRowMenuEl',
  'workerBusy',
  'workerLocked',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import { useI18n } from '../../../composables/useI18n.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
</script>

<style scoped>
.gw-pop{position:fixed;z-index:1400;box-sizing:border-box;width:190px;max-height:calc(100vh - 16px);overflow-y:auto;display:flex;flex-direction:column;gap:4px;padding:6px;border:1px solid var(--gw-line-3);border-radius:8px;background:var(--gw-surface);box-shadow:0 8px 24px rgba(15,23,42,.18)}
.gw-pop.is-measuring{visibility:hidden;pointer-events:none}
.gw-pop .gw-danger{color:var(--gw-bad-fg-3)}
.gw-danger{color:var(--gw-bad-fg-2)!important;border-color:var(--gw-bad-line)!important}
.gw-danger:hover{background:var(--gw-bad-bg)!important;border-color:var(--gw-bad-line-2)!important}
</style>
