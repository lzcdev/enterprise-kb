/** HTTP 客户端：统一处理 baseURL、JWT 注入、401 静默续期与跳登录。
 *
 * 为什么用 axios 拦截器而不是每个组件手动带 token？
 * token 过期是全局事件——如果在每个 API 调用处各写一遍 401 处理，
 * 漏掉一处就会出现"页面挂着但数据请求全失败"的诡异状态。拦截器是单点治理。
 *
 * access token 过期（401）时的处理：
 *   1. 若本地有 refresh token，调用 /auth/refresh 换新会话（单飞，避免并发请求刷爆）；
 *   2. 续期成功后用新 token 重放原请求一次（_retried 标记防死循环）；
 *   3. 续期失败（refresh token 也过期/被吊销）则清空会话并跳登录页。
 */
import axios, { type AxiosError, type InternalAxiosRequestConfig } from 'axios'
import { useAuthStore } from '@/stores/auth'

const http = axios.create({
  baseURL: import.meta.env.VITE_API_BASE || '/api',
  timeout: 120000, // LLM 生成慢，超时给足
})

http.interceptors.request.use((config) => {
  const auth = useAuthStore()
  if (auth.token) {
    config.headers.Authorization = `Bearer ${auth.token}`
  }
  return config
})

// 并发请求同时 401 时只发起一次 refresh，其余请求等待同一个 Promise
let refreshPromise: Promise<boolean> | null = null

function refreshOnce() {
  if (!refreshPromise) {
    const auth = useAuthStore()
    refreshPromise = auth.refreshSession().finally(() => {
      refreshPromise = null
    })
  }
  return refreshPromise
}

function redirectToLogin() {
  if (window.location.pathname.startsWith('/login')) return
  const current = window.location.pathname + window.location.search
  window.location.href = `/login?redirect=${encodeURIComponent(current)}`
}

http.interceptors.response.use(
  (response) => response,
  (error: AxiosError) => {
    // 登录/二次验证/SSO/刷新/退出接口的 401 是"凭证错误"的业务反馈，交给调用方展示文案；
    // 不能全局跳登录页，否则 MFA 第二步输错动态码会被直接刷新回第一步。
    const url = error.config?.url || ''
    const authEndpoint = url.startsWith('/auth/login')
      || url.startsWith('/auth/mfa/verify')
      || url.startsWith('/auth/sso/')
      || url.startsWith('/auth/refresh')
      || url.startsWith('/auth/logout')
    const original = error.config as (InternalAxiosRequestConfig & { _retried?: boolean }) | undefined
    if (error.response?.status === 401 && !authEndpoint && original && !original._retried) {
      const auth = useAuthStore()
      if (auth.refreshToken) {
        original._retried = true
        return refreshOnce().then((ok) => {
          if (ok) {
            return http(original)
          }
          redirectToLogin()
          return Promise.reject(error)
        })
      }
      auth.clearSession()
      redirectToLogin()
    }
    return Promise.reject(error)
  },
)

/** 把后端 detail（可能是字符串或数组）统一成中文提示。 */
export function errorMessage(error: unknown): string {
  if (axios.isAxiosError(error)) {
    const detail = (error.response?.data as { detail?: unknown })?.detail
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) return detail.map((d) => d.msg ?? String(d)).join('；')
    return error.message
  }
  return String(error)
}

export default http
