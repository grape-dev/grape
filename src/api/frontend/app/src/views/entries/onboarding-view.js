;(function () {
  ;['bridge.css', 'viewcss/onboarding-view.css', 'viewcss/bind-dialog.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=f1928125'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import OnboardingView from '../OnboardingView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) _app.unmount()
  _app = createApp(OnboardingView, props || {})
  _app.mount(el)
}
window.renderOnboarding = function (props) {
  mount(props || {})
}