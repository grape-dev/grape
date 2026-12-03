<template>
  <AGModal :open="open" :title="t('title')" @close="$emit('close')">
    <div class="sag">
      <section v-if="guide.credential.length" class="sag__section">
        <div class="sag__head">{{ t('credential_title') }}</div>
        <div class="sag__desc">{{ t('credential_desc') }}</div>
        <div v-for="p in guide.credential" :key="'c-' + p.plugin" class="sag__row">
          <div class="sag__meta">
            <div class="sag__name">{{ p.display_name }}</div>
            <div class="sag__fields">
              <span v-for="f in p.missing_fields" :key="f.key" class="sag__field">
                {{ f.label || f.key }}
                <em v-if="f.required" class="sag__req">{{ t('required_tag') }}</em>
              </span>
            </div>
          </div>
          <AGButton size="sm" @click="$emit('go', p.plugin)">{{ t('go_config') }}</AGButton>
        </div>
      </section>

      <section v-if="guide.missing.length" class="sag__section">
        <div class="sag__head">{{ t('missing_title') }}</div>
        <div class="sag__desc">{{ t('missing_desc') }}</div>
        <div v-for="p in guide.missing" :key="'m-' + p.name" class="sag__row">
          <div class="sag__meta">
            <div class="sag__name">{{ p.display_name }}</div>
            <div v-if="p.credential" class="sag__sub">
              {{ t('credential_secondary') }}
            </div>
          </div>
          <AGButton v-if="p.market_status === 'listed'" size="sm" @click="$emit('go', p.name)">
            {{ t('go_install') }}
          </AGButton>
          <span v-else class="sag__unknown">{{ t('unknown_plugin') }}</span>
        </div>
      </section>

      <section v-if="guide.cleared.length" class="sag__section">
        <div class="sag__head">{{ t('cleared_title') }}</div>
        <div class="sag__desc">{{ t('cleared_desc') }}</div>
        <div v-for="p in guide.cleared" :key="'x-' + p.name" class="sag__row">
          <div class="sag__meta">
            <div class="sag__name">{{ p.display_name }}</div>
          </div>
        </div>
      </section>
    </div>
    <template #footer>
      <AGButton size="sm" variant="plain" @click="$emit('close')">{{ t('later') }}</AGButton>
    </template>
  </AGModal>
</template>

<script setup>
import AGModal from '@/components/ui/AGModal.vue'
import AGButton from '@/components/ui/AGButton.vue'

const G = globalThis

defineProps({
  open: { type: Boolean, default: false },
  guide: {
    type: Object,
    default: function () {
      return { credential: [], missing: [], cleared: [], empty: true }
    },
  },
})
defineEmits(['close', 'go'])

function t(key) {
  const full = 'skills.scene_apply_guide.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : SCENE_APPLY_GUIDE_DEFAULTS[key] || key
}

const SCENE_APPLY_GUIDE_DEFAULTS = {
  title: '场景已应用，还有待完善项',
  credential_title: '插件凭据未配置',
  credential_desc: '以下插件已安装但缺少凭据，配置后相关节点才能正常运行。',
  credential_secondary: '该插件同时缺少凭据，安装后请补齐。',
  missing_title: '插件未安装',
  missing_desc: '场景节点引用了以下插件，安装后相关节点才能正常运行。',
  cleared_title: '个人插件已清理',
  cleared_desc: '跨仓库应用时不携带个人插件，以下插件已被移除，请在目标仓库重新选择或安装。',
  go_config: '去配置',
  go_install: '去安装',
  unknown_plugin: '市场未收录',
  required_tag: '必填',
  later: '稍后处理',
}
</script>

<style scoped>
.sag__section + .sag__section {
  margin-top: var(--s-4);
}
.sag__head {
  font-weight: 600;
  margin-bottom: var(--s-1);
}
.sag__desc {
  color: var(--c-text-2, #667085);
  font-size: var(--f-small, 12px);
  margin-bottom: var(--s-2);
}
.sag__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--s-3);
  padding: var(--s-2) 0;
  border-top: 1px solid var(--c-border, rgba(0, 0, 0, 0.06));
}
.sag__meta {
  min-width: 0;
}
.sag__name {
  font-weight: 500;
  overflow-wrap: anywhere;
}
.sag__fields {
  display: flex;
  flex-wrap: wrap;
  gap: var(--s-1);
  margin-top: 2px;
}
.sag__field {
  font-size: var(--f-small, 12px);
  color: var(--c-text-2, #667085);
}
.sag__req {
  font-style: normal;
  color: var(--c-danger, #d92d20);
  margin-left: 2px;
}
.sag__sub {
  font-size: var(--f-small, 12px);
  color: var(--c-text-2, #667085);
  margin-top: 2px;
}
.sag__unknown {
  font-size: var(--f-small, 12px);
  color: var(--c-text-2, #667085);
  white-space: nowrap;
}
</style>
