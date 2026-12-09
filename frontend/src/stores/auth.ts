/** 登录状态：token 与租户身份存 localStorage，刷新页面不掉登录。
 *
 * 安全说明：localStorage 里的 token 可被 XSS 读取，生产应改 HttpOnly Cookie；
 * 这里用 localStorage 是为了教学直观，并在 README 里标明这个边界。
 */
import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import http from '@/api/client'

interface LoginResult {
  access_token: string
  tenant_id: string
  role: string
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string | null>(localStorage.getItem('kb_token'))
  const tenantId = ref<string>(localStorage.getItem('kb_tenant') || 'default')
  const role = ref<string>(localStorage.getItem('kb_role') || 'user')

  const isLoggedIn = computed(() => !!token.value)
  const isAdmin = computed(() => role.value === 'admin')

  /** 教学 demo 用：调 /auth/token 换 token。生产应换成真实登录接口。 */
  async function login(targetTenant: string, targetRole: 'user' | 'admin' = 'user') {
    const { data } = await http.post<LoginResult>('/auth/token', {
      tenant_id: targetTenant,
      role: targetRole,
    })
    token.value = data.access_token
    tenantId.value = data.tenant_id
    role.value = targetRole
    localStorage.setItem('kb_token', data.access_token)
    localStorage.setItem('kb_tenant', data.tenant_id)
    localStorage.setItem('kb_role', targetRole)
  }

  function logout() {
    token.value = null
    tenantId.value = 'default'
    role.value = 'user'
    localStorage.removeItem('kb_token')
    localStorage.removeItem('kb_tenant')
    localStorage.removeItem('kb_role')
  }

  return { token, tenantId, role, isLoggedIn, isAdmin, login, logout }
})
