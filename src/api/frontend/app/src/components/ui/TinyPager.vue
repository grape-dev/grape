<template>
  <div
    v-if="visible"
    class="tiny-pager tiny-pager__number"
    role="navigation"
    :aria-label="pt('nav')"
  >
    <div class="tiny-pager__group tiny-pager__pull-left">
      <div class="tiny-pager__total">
        <span>{{ pt('total') }}</span>
        <span class="tiny-pager__total-num">{{ totalComputed }}</span>
      </div>
    </div>
    <div class="tiny-pager__group tiny-pager__sizes">
      <select
        class="tiny-pager__size-select"
        :value="pageSize"
        :aria-label="pt('size')"
        :title="pt('size')"
        @change="onSizeChange"
      >
        <option v-for="s in pageSizes" :key="s" :value="s">{{ s }}</option>
      </select>
    </div>
    <button
      type="button"
      class="tiny-pager__btn-prev"
      :title="pt('prev')"
      :aria-label="pt('prev')"
      :disabled="page <= 1"
      @click="changePage(page - 1)"
    >
      <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
        <path
          d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"
        ></path>
      </svg>
    </button>
    <div class="tiny-pager__group">
      <ul class="tiny-pager__pages">
        <template v-for="(pn, i) in pageNums" :key="i">
          <li v-if="pn === '…'" class="is-ellipsis">…</li>
          <li
            v-else
            role="button"
            tabindex="0"
            :class="{ 'is-active': pn === page }"
            :aria-label="pt('page_label', { page: pn })"
            :aria-current="pn === page ? 'page' : undefined"
            @click="changePage(pn)"
            @keydown.enter.prevent="changePage(pn)"
          >
            {{ pn }}
          </li>
        </template>
      </ul>
    </div>
    <button
      type="button"
      class="tiny-pager__btn-next"
      :title="pt('next')"
      :aria-label="pt('next')"
      :disabled="page >= totalPages"
      @click="changePage(page + 1)"
    >
      <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
        <path
          d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"
        ></path>
      </svg>
    </button>
    <div class="tiny-pager__group">
      <div class="tiny-pager__goto">
        <span class="tiny-pager__goto-text">{{ pt('goto') }}</span>
        <input
          v-model="gotoDraft"
          type="text"
          inputmode="numeric"
          :aria-label="pt('goto_page')"
          @change="applyGoto"
          @keydown.enter.prevent="applyGoto"
        />
        <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ pt('unit') }}</span>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'

const props = defineProps({
  page: { type: Number, required: true },
  pageSize: { type: Number, default: null },
  pageSizes: { type: Array, default: () => [] },
  total: { type: Number, default: 0 },
  visible: { type: Boolean, default: true },
})
const emit = defineEmits(['change-page', 'change-page-size'])

const G = globalThis
const gotoDraft = ref(String(props.page || 1))

function pt(key, params) {
  const full = 'tasks.pager.' + key
  return G.I18N && typeof G.I18N.t === 'function' ? G.I18N.t(full, params) : full
}

const totalComputed = computed(() => Number(props.total) || 0)
const totalPages = computed(() => {
  if (!props.pageSize) return 1
  return Math.max(1, Math.ceil(totalComputed.value / props.pageSize))
})
const pageNums = computed(() => {
  const tp = totalPages.value
  if (tp <= 7) return Array.from({ length: tp }, (_, i) => i + 1)
  const cur = Math.min(Math.max(1, props.page), tp)
  const wanted = new Set([1, tp, cur, cur - 1, cur + 1])
  const sorted = [...wanted].filter((n) => n >= 1 && n <= tp).sort((a, b) => a - b)
  const out = []
  sorted.forEach((n, i) => {
    if (i > 0 && n - sorted[i - 1] > 1) out.push('…')
    out.push(n)
  })
  return out
})

watch(
  () => props.page,
  (p) => {
    gotoDraft.value = String(p)
  }
)

function changePage(n) {
  const target = Math.min(Math.max(1, Number(n) || 1), totalPages.value)
  if (target === props.page) return
  emit('change-page', target)
}
function onSizeChange(ev) {
  emit('change-page-size', Number(ev.target.value))
}
function applyGoto() {
  const digits = String(gotoDraft.value == null ? '' : gotoDraft.value).replace(/\D/g, '')
  if (!digits) {
    gotoDraft.value = String(props.page)
    return
  }
  const target = Math.min(Math.max(1, parseInt(digits, 10)), totalPages.value)
  gotoDraft.value = String(target)
  changePage(target)
}
</script>

<style scoped>
.tiny-pager {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  padding: 12px 0;
  font-size: 14px;
  color: var(--t);
  row-gap: 8px;
}
.tiny-pager__group {
  display: inline-flex;
  align-items: center;
  min-width: 0;
}
.tiny-pager__pull-left {
  margin-right: auto;
}
.tiny-pager__total {
  display: inline-flex;
  align-items: center;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: var(--t);
}
.tiny-pager__total-num {
  margin-left: 8px;
  font-variant-numeric: tabular-nums;
}
.tiny-pager__sizes {
  display: inline-flex;
  align-items: center;
  margin-right: 16px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
}
.tiny-pager__size-select {
  height: 32px;
  min-width: 70px;
  padding: 0 26px 0 12px;
  border: 1px solid var(--b);
  border-radius: 6px;
  background-color: var(--c);
  background-image:
    linear-gradient(45deg, transparent 50%, var(--t2) 50%),
    linear-gradient(135deg, var(--t2) 50%, transparent 50%);
  background-position:
    right 15px center,
    right 10px center;
  background-size: 5px 5px, 5px 5px;
  background-repeat: no-repeat;
  box-shadow: none;
  font-size: 14px;
  color: var(--t);
  outline: none;
  cursor: pointer;
  appearance: none;
  -webkit-appearance: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__size-select:hover {
  border-color: var(--b-strong);
}
.tiny-pager__size-select:focus {
  border-color: var(--t);
  box-shadow: none;
}
.tiny-pager__btn-prev,
.tiny-pager__btn-next {
  width: 22px;
  height: 32px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: none;
  border-radius: 0;
  background: none;
  color: var(--t3);
  flex: none;
  transition: color 0.15s;
}
.tiny-pager__btn-prev {
  margin-left: 6px;
}
.tiny-pager__btn-next {
  margin-left: 10px;
  margin-right: 10px;
}
.tiny-pager__btn-prev:hover:not(:disabled),
.tiny-pager__btn-next:hover:not(:disabled) {
  background: none;
  color: var(--t);
}
.tiny-pager__btn-prev svg,
.tiny-pager__btn-next svg {
  width: 16px;
  height: 16px;
  display: block;
  fill: currentColor;
}
.tiny-pager__btn-prev:disabled,
.tiny-pager__btn-next:disabled {
  color: var(--b);
  cursor: not-allowed;
  background: none;
}
.tiny-pager__pages {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  margin: 0;
  padding: 0;
  list-style: none;
}
.tiny-pager__pages li {
  min-width: 32px;
  height: 32px;
  padding: 0 9px;
  margin-right: 2px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  line-height: 1;
  color: var(--t2);
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  user-select: none;
  transition: background 0.15s, color 0.15s;
}
.tiny-pager__pages li:last-child {
  margin-right: 0;
}
.tiny-pager__pages li:hover {
  background: var(--hover-row);
  color: var(--t);
}
.tiny-pager__pages li.is-active {
  background: var(--chip-bg);
  color: var(--t);
  font-weight: 700;
}
.tiny-pager__pages li.is-active:hover {
  background: var(--chip-bg);
  color: var(--t);
}
.tiny-pager__pages li.is-ellipsis {
  cursor: default;
  color: var(--t3);
}
.tiny-pager__pages li.is-ellipsis:hover {
  background: none;
  color: var(--t3);
}
.tiny-pager__goto {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: var(--t);
}
.tiny-pager__goto input {
  width: 44px;
  height: 32px;
  padding: 0 6px;
  border: 1px solid var(--b);
  border-radius: 6px;
  background: var(--c);
  box-shadow: none;
  font-size: 14px;
  line-height: 30px;
  text-align: center;
  color: var(--t);
  outline: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__goto input:hover {
  border-color: var(--b-strong);
}
.tiny-pager__goto input:focus {
  border-color: var(--t);
  box-shadow: none;
}
@media (max-width: 760px) {
  .tiny-pager {
    padding: 12px 0 4px;
    justify-content: center;
  }
  .tiny-pager__pull-left {
    margin-right: 0;
    width: 100%;
    justify-content: center;
  }
  .tiny-pager__sizes {
    width: 100%;
    justify-content: center;
    margin-right: 0;
  }
  .tiny-pager__goto {
    margin-left: 0;
  }
  .tiny-pager__btn-prev {
    margin-left: 0;
  }
  .tiny-pager__btn-next {
    margin-right: 0;
  }
}
</style>