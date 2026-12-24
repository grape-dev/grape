;(function () {
  ;['viewcss/login-view.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=1737f541'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import LoginView from '../LoginView.vue'

const el = document.getElementById('loginVueHost')
if (el) {
  createApp(LoginView).mount(el)
}