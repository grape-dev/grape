// 轻量 i18n 组合式入口（Vue3 app 侧统一入口）。
//
// 仓库的语言包机制在 shell：`shell/js/i18n.js` 载入 `shell/locales/{zh,en}/*.json`，
// 暴露全局 `I18N.t(key, params)`，切换语言时派发 `grape:langchange` 事件。Vue 页面不需要
// 再各自维护一份 UI_TEXT 中文兜底表（那正是 PR #4478 复审指出的硬编码中文来源）：
// `useI18n('admin.system_llm')` 之后所有文案都从语言包取键。
//
// 用法：
//   const { t } = useI18n('admin.system_llm')
//   t('title')                          // -> admin.system_llm.title
//   t('total', { n: 3 })               // -> {n} 由 I18N._interpolate 替换
//
// 语言切换：内部用版本号触发重渲染（模板里的 t() 读取该 ref，切换即重算），
// 与 I18N.setLang 派发的事件对齐。语言包未加载 / 旧壳无 I18N 时回退到键名本身，
// 保证首帧不炸（e2e 里语言包是异步加载的）。
import { onMounted, onUnmounted, ref } from 'vue'

export function useI18n(namespace = '') {
  const version = ref(0)
  const bump = () => { version.value += 1 }

  function fullKey(key) {
    const k = String(key == null ? '' : key)
    return namespace ? `${namespace}.${k}` : k
  }

  function t(key, params) {
    // 读取 version 建立渲染依赖：grape:langchange 后模板自动重算。
    void version.value
    const k = fullKey(key)
    const i18n = globalThis.I18N
    if (i18n && typeof i18n.t === 'function') {
      const out = i18n.t(k, params || {})
      // I18N.t 缺键时原样返回键名：此时别再拼一层命名空间当文案。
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
    // 语言包异步加载完成可能不派发事件：挂载后再补一次，避免首帧停在键名。
    bump()
  })
  onUnmounted(() => {
    globalThis.removeEventListener('grape:langchange', bump)
  })

  return { t, lang: currentLang, version }
}