/** 登录状态：token 与账号身份存 localStorage，刷新页面不掉登录。
 *
 * 安全说明：localStorage 里的 token 可被 XSS 读取，生产应改 HttpOnly Cookie；
 * 这里用 localStorage 是为了便于理解，并在 README 里标明这个边界。
 *
 * MFA：账号开启多因素后 /auth/login 只返回 { mfa_required, mfa_token }，
 * 没有 access_token；必须再调用 verifyMfa 提交 6 位动态码（或恢复码）才建立会话。
 *
 * Refresh Token：登录/二次验证/SSO 换票都会返回短期 access_token + 长期 refresh_token；
 * access token 过期（401）时由 axios 拦截器调用 refreshSession 静默续期并重放原请求。
 */
import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import http from '@/api/client'

export interface SessionResult {
  access_token: string
  token_type: string
  expires_in: number
  refresh_token?: string
  refresh_expires_in?: number
  username: string
  tenant_id: string
  role: 'user' | 'admin'
  next?: string
}

interface MfaChallenge {
  mfa_required: true
  mfa_token: string
}

export interface LoginOutcome {
  mfaRequired: boolean
  mfaToken?: string
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string | null>(localStorage.getItem('kb_token'))
  const refreshToken = ref<string | null>(localStorage.getItem('kb_refresh_token'))
  const username = ref<string>(localStorage.getItem('kb_username') || '')
  const tenantId = ref<string>(localStorage.getItem('kb_tenant') || 'default')
  const role = ref<string>(localStorage.getItem('kb_role') || 'user')

  const isLoggedIn = computed(() => !!token.value)
  const isAdmin = computed(() => role.value === 'admin')

  /** 把一次登录/刷新结果写入状态与 localStorage（密码登录 / MFA / SSO / refresh 共用）。 */
  function applySession(data: SessionResult) {
    token.value = data.access_token
    username.value = data.username
    tenantId.value = data.tenant_id
    role.value = data.role
    localStorage.setItem('kb_token', data.access_token)
    localStorage.setItem('kb_username', data.username)
    localStorage.setItem('kb_tenant', data.tenant_id)
    localStorage.setItem('kb_role', data.role)
    if (data.refresh_token) {
      refreshToken.value = data.refresh_token
      localStorage.setItem('kb_refresh_token', data.refresh_token)
    }
  }

  /** 账号密码登录：身份由后端账号记录决定（tenant_id 从账号表取，客户端不能自报）。
   *  返回 mfaRequired 时尚未拿到 token，需要用 mfaToken 继续第二步验证。 */
  async function login(name: string, password: string): Promise<LoginOutcome> {
    const { data } = await http.post<SessionResult | MfaChallenge>('/auth/login', {
      username: name,
      password,
    })
    if ((data as MfaChallenge).mfa_required) {
      return { mfaRequired: true, mfaToken: (data as MfaChallenge).mfa_token }
    }
    applySession(data as SessionResult)
    return { mfaRequired: false }
  }

  /** 登录第二步：mfa_token + 动态码/恢复码换 access token。 */
  async function verifyMfa(mfaToken: string, code: string) {
    const { data } = await http.post<SessionResult>('/auth/mfa/verify', {
      mfa_token: mfaToken,
      code,
    })
    applySession(data)
  }

  /** 静默续期：用 refresh token 换新会话（旧 refresh token 立即作废）。
   *  成功返回 true；失败（过期/被吊销/重放检测）清理本地会话并返回 false。 */
  async function refreshSession(): Promise<boolean> {
    if (!refreshToken.value) return false
    try {
      const { data } = await http.post<SessionResult>('/auth/refresh', {
        refresh_token: refreshToken.value,
      })
      applySession(data)
      return true
    } catch {
      clearSession()
      return false
    }
  }

  /** 启用/关闭 MFA / 改密会让后端 token_version+1，旧的 access token 失效，这里替换为新 token。 */
  function updateToken(newToken: string) {
    token.value = newToken
    localStorage.setItem('kb_token', newToken)
  }

  /** 只清本地会话（不发请求）：拦截器在刷新失败时用。 */
  function clearSession() {
    token.value = null
    refreshToken.value = null
    username.value = ''
    tenantId.value = 'default'
    role.value = 'user'
    localStorage.removeItem('kb_token')
    localStorage.removeItem('kb_refresh_token')
    localStorage.removeItem('kb_username')
    localStorage.removeItem('kb_tenant')
    localStorage.removeItem('kb_role')
  }

  /** 退出登录：先清本地状态，再尽力通知后端吊销 refresh token 家族（失败不影响退出）。 */
  async function logout() {
    const rt = refreshToken.value
    clearSession()
    if (rt) {
      try {
        await http.post('/auth/logout', { refresh_token: rt })
      } catch {
        // 后端不可达时本地已退出；refresh token 会在有效期后自然失效
      }
    }
  }

  return {
    token, refreshToken, username, tenantId, role, isLoggedIn, isAdmin,
    applySession, login, verifyMfa, refreshSession, updateToken, clearSession, logout,
  }
})
