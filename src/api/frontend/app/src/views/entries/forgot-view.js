import { createApp } from 'vue'
import ForgotView from '../ForgotView.vue'

const el = document.getElementById('forgotVueHost')
if (el) {
  createApp(ForgotView).mount(el)
}