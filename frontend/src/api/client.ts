/** HTTP 客户端：统一处理 baseURL、JWT 注入、401 跳登录。
 *
 * 为什么用 axios 拦截器而不是每个组件手动带 token？
 * token 过期是全局事件——如果在每个 API 调用处各写一遍 401 处理，
 * 漏掉一处就会出现"页面挂着但数据请求全失败"的诡异状态。拦截器是单点治理。
 */
import axios, { type AxiosError } from 'axios'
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

http.interceptors.response.use(
  (response) => response,
  (error: AxiosError) => {
    // 登录/二次验证/SSO 接口的 401 是"凭证错误"的业务反馈，交给调用方展示文案；
    // 不能全局跳登录页，否则 MFA 第二步输错动态码会被直接刷新回第一步。
    const url = error.config?.url || ''
    const authEndpoint = url.startsWith('/auth/login')
      || url.startsWith('/auth/mfa/verify')
      || url.startsWith('/auth/sso/')
    if (error.response?.status === 401 && !authEndpoint) {
      const auth = useAuthStore()
      auth.logout()
      // 避免每个页面自己处理跳转：统一跳登录并带上来源路径
      const current = window.location.pathname
      window.location.href = `/login?redirect=${encodeURIComponent(current)}`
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
