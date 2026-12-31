/** 登录状态：token 与账号身份存 localStorage，刷新页面不掉登录。
 *
 * 安全说明：localStorage 里的 token 可被 XSS 读取，生产应改 HttpOnly Cookie；
 * 这里用 localStorage 是为了便于理解，并在 README 里标明这个边界。
 */
import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import http from '@/api/client'

interface LoginResult {
  access_token: string
  token_type: string
  expires_in: number
  username: string
  tenant_id: string
  role: 'user' | 'admin'
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string | null>(localStorage.getItem('kb_token'))
  const username = ref<string>(localStorage.getItem('kb_username') || '')
  const tenantId = ref<string>(localStorage.getItem('kb_tenant') || 'default')
  const role = ref<string>(localStorage.getItem('kb_role') || 'user')

  const isLoggedIn = computed(() => !!token.value)
  const isAdmin = computed(() => role.value === 'admin')

  /** 账号密码登录：身份由后端账号记录决定（tenant_id 从账号表取，客户端不能自报）。 */
  async function login(name: string, password: string) {
    const { data } = await http.post<LoginResult>('/auth/login', {
      username: name,
      password,
    })
    token.value = data.access_token
    username.value = data.username
    tenantId.value = data.tenant_id
    role.value = data.role
    localStorage.setItem('kb_token', data.access_token)
    localStorage.setItem('kb_username', data.username)
    localStorage.setItem('kb_tenant', data.tenant_id)
    localStorage.setItem('kb_role', data.role)
  }

  function logout() {
    token.value = null
    username.value = ''
    tenantId.value = 'default'
    role.value = 'user'
    localStorage.removeItem('kb_token')
    localStorage.removeItem('kb_username')
    localStorage.removeItem('kb_tenant')
    localStorage.removeItem('kb_role')
  }

  return { token, username, tenantId, role, isLoggedIn, isAdmin, login, logout }
})
