<template>
      <section v-if="pview === 'create'" class="gw-card gw-form-page">
        <div class="gw-page-head">
          <button type="button" class="gw-back-icon" @click="goProviderList" :aria-label="tr('back')" :title="tr('back')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
          <div class="gw-page-title"><h3>{{ tr('provider_create') }}<span class="gw-help-icon" :title="tr('provider_create_sub')" tabindex="0">?</span></h3></div>
        </div>

        <div class="gw-form-body">
          <section class="gw-form-section">
            <div class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('provider_name') }} <em>*</em><span class="gw-help-icon" :title="tr('provider_name_hint')" tabindex="0">?</span></span>
                <input v-model.trim="pform.name" class="ipt" :placeholder="'devbox-prod-01'" maxlength="64" />
              </label>

              <label class="gw-field">
                <span>{{ tr('platform') }} <em>*</em></span>
                <select v-model="pform.platform" class="ipt" @change="onPlatformChange">
                  <option v-for="p in platforms" :key="p.platform" :value="p.platform">{{ p.display_name || p.platform }}</option>
                </select>
              </label>
            </div>

            <div class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('api_url') }} <em>*</em><span class="gw-help-icon" :title="tr('api_url_hint')" tabindex="0">?</span></span>
                <input v-model.trim="pform.endpoint" class="ipt" type="url" inputmode="url"
                       spellcheck="false" placeholder="https://sandbox.example.com" />
              </label>

              <label class="gw-field">
                <span>{{ tr('api_key') }} <em>*</em><span class="gw-help-icon" :title="tr('api_key_hint')" tabindex="0">?</span></span>
                <div class="gw-key-wrap">
                  <input v-model.trim="pform.api_key" class="ipt" :type="showApiKey ? 'text' : 'password'"
                         autocomplete="new-password" spellcheck="false" :placeholder="tr('api_key_placeholder')" />
                  <button type="button" class="gw-key-toggle" @click="toggleApiKey">
                    {{ showApiKey ? tr('hide') : tr('show') }}
                  </button>
                </div>
              </label>
            </div>
            <div v-if="pform.platform === 'cubesandbox'" class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('cube_proxy_ip') }}<span class="gw-help-icon" :title="tr('cube_proxy_ip_hint')" tabindex="0">?</span></span>
                <input v-model.trim="pform.proxy_node_ip" class="ipt" placeholder="cube.example.com" @blur="inferCubeProxy('create')" />
              </label>
              <label class="gw-field">
                <span>{{ tr('cube_proxy_port') }}</span>
                <input v-model.number="pform.proxy_port" class="ipt" type="number" min="1" max="65535" placeholder="80" />
              </label>
            </div>
            <label v-if="pform.platform === 'cubesandbox'" class="gw-field">
              <span>{{ tr('sandbox_domain') }}</span>
              <input v-model.trim="pform.sandbox_domain" class="ipt" placeholder="cube.app" />
            </label>
            <div v-if="pform.platform === 'cubesandbox'" class="gw-form-note">
              <b>{{ tr('cube_proxy_note_title') }}</b>
              <p>{{ tr('cube_proxy_note_body') }}</p>
            </div>
            <ProviderDynamicFields :groups="groupsFor(pform.platform)" :model="pform" />
          </section>

          <section class="gw-form-section">
            <h4>{{ tr('capacity') }}<span class="gw-help-icon" :title="tr('capacity_hint')" tabindex="0">?</span></h4>
            <div class="gw-field">
              <div class="gw-number-wrap">
                <input v-model.number="pform.max_sandboxes" class="ipt" type="number" min="1" max="20" :aria-label="tr('max_sandboxes')" />
                <span>{{ tr('sandboxes_unit') }}</span>
              </div>
            </div>
          </section>

        </div>

        <div class="gw-form-footer">
          <button class="btn btn-o" @click="goProviderList">{{ tr('cancel') }}</button>
          <button class="btn" :disabled="busy || !canCreateProvider" @click="createProvider">
            {{ busy ? tr('creating') : tr('create_provider_btn') }}
          </button>
        </div>
      </section>

      <section v-else class="gw-card gw-form-page">
        <div class="gw-page-head">
          <button type="button" class="gw-back-icon" @click="goProviderList" :aria-label="tr('back')" :title="tr('back')"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
          <div class="gw-page-title"><h3>{{ tr('edit_provider') }}<span class="gw-help-icon" :title="tr('edit_hint')" tabindex="0">?</span></h3></div>
        </div>
        <div class="gw-form-body">
          <section class="gw-form-section">
            <div class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('provider_name') }} <em>*</em></span>
                <input v-model.trim="editForm.name" class="ipt" maxlength="191" />
              </label>
              <label class="gw-field">
                <span>{{ tr('platform') }}</span>
                <input :value="editForm.platform" class="ipt" disabled />
              </label>
            </div>
            <div class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('api_url') }} <em>*</em></span>
                <input v-model.trim="editForm.endpoint" class="ipt" type="url" inputmode="url" spellcheck="false" />
              </label>
              <label class="gw-field">
                <span>{{ tr('api_key_keep') }}</span>
                <input v-model.trim="editForm.api_key" class="ipt" type="password" :placeholder="tr('api_key_keep_ph')" />
              </label>
            </div>
            <div v-if="editForm.platform === 'cubesandbox'" class="gw-field-row">
              <label class="gw-field">
                <span>{{ tr('cube_proxy_ip') }}<span class="gw-help-icon" :title="tr('cube_proxy_ip_hint')" tabindex="0">?</span></span>
                <input v-model.trim="editForm.proxy_node_ip" class="ipt" placeholder="cube.example.com" @blur="inferCubeProxy('edit')" />
              </label>
              <label class="gw-field">
                <span>{{ tr('cube_proxy_port') }}</span>
                <input v-model.number="editForm.proxy_port" class="ipt" type="number" min="1" max="65535" placeholder="80" />
              </label>
            </div>
            <label v-if="editForm.platform === 'cubesandbox'" class="gw-field">
              <span>{{ tr('sandbox_domain') }}</span>
              <input v-model.trim="editForm.sandbox_domain" class="ipt" placeholder="cube.app" />
            </label>
            <div v-if="editForm.platform === 'cubesandbox'" class="gw-form-note">
              <b>{{ tr('cube_proxy_note_title') }}</b>
              <p>{{ tr('cube_proxy_note_body') }}</p>
            </div>
            <ProviderDynamicFields :groups="groupsFor(editForm.platform)" :model="editForm" />
          </section>
          <section class="gw-form-section">
            <h4>{{ tr('capacity') }}</h4>
            <div class="gw-field">
              <div class="gw-number-wrap">
                <input v-model.number="editForm.max_sandboxes" class="ipt" type="number" min="1" max="20" :aria-label="tr('max_sandboxes')" />
                <span>{{ tr('sandboxes_unit') }}</span>
              </div>
            </div>
          </section>
        </div>
        <div class="gw-form-footer">
          <button class="btn btn-o" @click="goProviderList">{{ tr('cancel') }}</button>
          <button class="btn" :disabled="busy || !editForm.name || !editForm.endpoint" @click="saveProviderEdit">{{ tr('save') }}</button>
        </div>
      </section>
</template>

<script setup>
const props = defineProps([
  'busy',
  'canCreateProvider',
  'createProvider',
  'editForm',
  'goProviderList',
  'inferCubeProxy',
  'onPlatformChange',
  'pform',
  'platforms',
  'pview',
  'saveProviderEdit',
  'showApiKey',
  'toggleApiKey',
])
// 文案仍走 admin.global_workers 命名空间：组件内自取短键 tr()，
// 语言切换由 useI18n 统一驱动，不复制页面语言状态。
import ProviderDynamicFields from './ProviderDynamicFields.vue'
import { useI18n } from '../../../composables/useI18n.js'
import { providerGroupsFor } from '../../../composables/adminPlatformFields.js'
const { t } = useI18n('admin.global_workers')
const tr = (key, params) => t(key, params)
function groupsFor(platform) {
  return providerGroupsFor(props.platforms, platform)
}
</script>

<style scoped>
.gw-form-note{margin:6px 0 2px;padding:10px 12px;border:1px solid var(--gw-line-3);background:var(--gw-soft);border-radius:8px;font-size:12px;color:var(--gw-muted-2);line-height:1.6}
.gw-form-note b{display:block;color:var(--gw-ink-4);font-size:12px;margin-bottom:3px}
.gw-form-note p{margin:0}
.gw-key-wrap{position:relative;display:flex}
.gw-key-toggle{position:absolute;right:8px;top:50%;transform:translateY(-50%);border:0;background:transparent;color:var(--gw-blue-2);font-size:11.5px;cursor:pointer}
.gw-number-wrap{display:flex;align-items:center;gap:8px}
.gw-number-wrap span{font-size:12.5px;color:var(--gw-muted-2)}
.gw-field{min-width:0}
:deep(.gw-field){min-width:0}
:deep(.gw-check-control){display:flex;align-items:center;height:40px;box-sizing:border-box;padding:0 11px;border:1px solid var(--gw-line-4);border-radius:9px;background:var(--gw-surface)}
:deep(.gw-check-control input){width:18px;height:18px;margin:0;accent-color:var(--gw-blue-2)}
:deep(.gw-field .ipt.gw-textarea){height:auto;min-height:84px;padding:10px 11px;line-height:1.5;resize:vertical}
</style>
