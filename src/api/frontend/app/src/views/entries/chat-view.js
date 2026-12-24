import { createApp } from 'vue'
import ChatView from '../ChatView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(ChatView, props || {})
  _app.mount(el)
}
function renderChatEntry(openConvId) {
  mount(openConvId ? { openConvId: String(openConvId) } : {})
  window.renderChat = renderChatEntry
}
window.renderChat = renderChatEntry
