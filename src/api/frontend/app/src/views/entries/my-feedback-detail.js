import { createApp } from 'vue'
import MyFeedbackDetail from '../MyFeedbackDetail.vue'

window.renderMyFeedbackDetail = function (feedbackId) {
  const el = document.getElementById('pageContent')
  if (!el) return
  createApp(MyFeedbackDetail, { feedbackId: feedbackId }).mount(el)
}
