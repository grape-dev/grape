import { onMounted, onUnmounted, ref } from 'vue'

export function useI18n(namespace = '') {
  const version = ref(0)
  const bump = () => { version.value += 1 }

  function fullKey(key) {
    const k = String(key == null ? '' : key)
    return namespace ? `${namespace}.${k}` : k
  }

  function t(key, params) {
    void version.value
    const k = fullKey(key)
    const i18n = globalThis.I18N
    if (i18n && typeof i18n.t === 'function') {
      const out = i18n.t(k, params || {})
      if (out !== undefined && out !== null && out !== '') return out
    }
    return k
  }

  function currentLang() {
    const i18n = globalThis.I18N
    if (i18n && typeof i18n.getLang === 'function') return i18n.getLang()
    return 'zh'
  }

  onMounted(() => {
    globalThis.addEventListener('grape:langchange', bump)
    bump()
  })
  onUnmounted(() => {
    globalThis.removeEventListener('grape:langchange', bump)
  })

  return { t, lang: currentLang, version }
}