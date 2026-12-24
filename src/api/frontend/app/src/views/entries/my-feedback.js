import { createApp } from 'vue'
import MyFeedback from '../MyFeedback.vue'

window.renderMyFeedback = function () {
  const el = document.getElementById('pageContent')
  if (!el) return
  createApp(MyFeedback).mount(el)
}
