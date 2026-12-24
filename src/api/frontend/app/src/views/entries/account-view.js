import { createApp } from 'vue'
import AccountView from '../AccountView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(AccountView, props || {})
  _app.mount(el)
}
window.renderAccount = function (tab) {
  mount(tab ? { initialTab: String(tab) } : {})
}
