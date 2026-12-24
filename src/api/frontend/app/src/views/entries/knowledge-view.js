import { createApp } from 'vue'
import KnowledgeView from '../KnowledgeView.vue'

let _app = null

const kbHandle = {
  get _isAlive() {
    return !!_app && !!document.querySelector('.knowledge-page')
  },
  unmount() {
    if (_app) {
      try {
        _app.unmount()
      } catch (e) {
      }
    }
    _app = null
    window._knowledgeVueApp = null
  },
}

window.renderKnowledge = function () {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) {
    try {
      _app.unmount()
    } catch (e) {
    }
  }
  el.innerHTML = ''
  _app = createApp(KnowledgeView)
  _app.mount(el)
  window._knowledgeVueApp = kbHandle
}
