;(function () {
  ;['bridge.css', 'ag-ui.css', 'viewcss/event-view.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=42f351df'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import EventView from '../EventView.vue'

let _app = null
function entryRender(data) {
  mount({ initialData: data })
}

function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(EventView, props || {})
  _app.mount(el)
  window.renderEventDetail = entryRender
}
window.renderEventDetail = entryRender
window.navEvent = function (seq) {
  const api = window.API
  if (!api) return
  api
    .get('/events/detail/' + seq)
    .then(function (data) {
      window.renderEventDetail(data)
      var titleEl = document.getElementById('pageTitle')
      if (titleEl) titleEl.textContent = window.I18N.t('events.page_title_prefix', { seq: seq })
    })
    .catch(function (e) {
      var status = (e && e.status) || 0
      if (status === 403) {
        window.app.showToast(window.I18N.t('events.nav_forbidden', { seq: seq }))
        return
      }
      var detail = (e && e.detail) || {}
      if (detail.max_seq && detail.max_seq > 0 && detail.max_seq !== seq)
        window.navEvent(detail.max_seq)
    })
}
