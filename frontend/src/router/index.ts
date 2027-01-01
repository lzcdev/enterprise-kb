/** 路由：登录页独立，其余页面在 MainLayout 里共享侧边栏。
 *
 * 路由守卫做两件事：未登录跳登录、已登录访问 /login 跳回首页。
 * 这是前端的第一道门（真正的安全边界仍在后端 JWT，前端拦不住恶意 curl）。
 */
import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/LoginView.vue'),
    meta: { public: true },
  },
  {
    path: '/sso/callback',
    name: 'sso-callback',
    component: () => import('@/views/SsoCallbackView.vue'),
    meta: { public: true },
  },
  {
    path: '/forgot-password',
    name: 'forgot-password',
    component: () => import('@/views/PasswordResetView.vue'),
    meta: { public: true },
  },
  {
    path: '/reset-password',
    name: 'reset-password',
    component: () => import('@/views/PasswordResetView.vue'),
    meta: { public: true },
  },
  {
    path: '/verify-email',
    name: 'verify-email',
    component: () => import('@/views/VerifyEmailView.vue'),
    meta: { public: true },
  },
  {
    path: '/',
    component: () => import('@/layouts/MainLayout.vue'),
    redirect: '/chat',
    children: [
      { path: 'chat', name: 'chat', component: () => import('@/views/ChatView.vue'), meta: { title: '问答工作台' } },
      { path: 'agent', name: 'agent', component: () => import('@/views/AgentView.vue'), meta: { title: 'Agent 工作台' } },
      { path: 'documents', name: 'documents', component: () => import('@/views/DocumentsView.vue'), meta: { title: '知识库管理' } },
      { path: 'tenants', name: 'tenants', component: () => import('@/views/TenantsView.vue'), meta: { title: '租户与配置' } },
      { path: 'users', name: 'users', component: () => import('@/views/UsersView.vue'), meta: { title: '账号管理' } },
      { path: 'audit', name: 'audit', component: () => import('@/views/AuditView.vue'), meta: { title: '审计日志' } },
      { path: 'security', name: 'security', component: () => import('@/views/SecurityView.vue'), meta: { title: '账号安全' } },
      { path: 'evaluation', name: 'evaluation', component: () => import('@/views/EvaluationView.vue'), meta: { title: '效果看板' } },
    ],
  },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.beforeEach((to) => {
  const auth = useAuthStore()
  if (!to.meta.public && !auth.isLoggedIn) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }
  if (to.name === 'login' && auth.isLoggedIn) {
    return { name: 'chat' }
  }
  return true
})

export default router
