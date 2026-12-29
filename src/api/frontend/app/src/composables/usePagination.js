import { computed, ref, watch } from 'vue'

export function usePagination({ initialPageSize, pageSizes = [], total, onChange }) {
  const page = ref(1)
  const pageSize = ref(initialPageSize)
  const gotoDraft = ref('1')
  const totalPages = computed(() => {
    if (!pageSize.value) return 1
    const value = typeof total === 'function' ? total() : total && typeof total === 'object' ? total.value : total
    return Math.max(1, Math.ceil((Number(value) || 0) / pageSize.value))
  })
  watch(page, (p) => {
    gotoDraft.value = String(p)
  })
  function changePage(n) {
    const target = Math.min(Math.max(1, Number(n) || 1), totalPages.value)
    page.value = target
    gotoDraft.value = String(target)
    if (typeof onChange === 'function') onChange()
  }
  function resetPage() {
    page.value = 1
    gotoDraft.value = '1'
  }
  function applyGoto() {
    const digits = String(gotoDraft.value == null ? '' : gotoDraft.value).replace(/\D/g, '')
    if (!digits) {
      gotoDraft.value = String(page.value)
      return
    }
    changePage(parseInt(digits, 10))
  }
  function onPageSizeChange(size) {
    if (!pageSizes.includes(size) || size === pageSize.value) return
    pageSize.value = size
    page.value = 1
    gotoDraft.value = '1'
    if (typeof onChange === 'function') onChange()
  }
  return { page, pageSize, gotoDraft, totalPages, changePage, resetPage, applyGoto, onPageSizeChange }
}