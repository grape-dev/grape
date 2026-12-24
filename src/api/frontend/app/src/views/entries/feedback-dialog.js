import { createApp } from 'vue'
import FeedbackDialog from '../FeedbackDialog.vue'

let _app = null
let _root = null

function ensureMounted() {
  if (_app) return
  const host = document.createElement('div')
  host.id = 'feedbackVueHost'
  document.body.appendChild(host)
  _app = createApp(FeedbackDialog)
  _root = _app.mount(host)
}

window.openFeedbackDialog = function (opts) {
  ensureMounted()
  if (_root && typeof _root.show === 'function') _root.show(opts || {})
}
