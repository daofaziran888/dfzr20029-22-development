import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import BatchTriageView from '@/views/BatchTriageView.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    { path: '/batch-triage', name: 'batch-triage', component: BatchTriageView },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
