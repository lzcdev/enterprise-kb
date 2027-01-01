<template>
  <div class="sso-callback">
    <el-icon class="is-loading" :size="28"><Loading /></el-icon>
    <p>正在完成企业 SSO 登录…</p>
  </div>
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Loading } from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore, type SessionResult } from '@/stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

onMounted(async () => {
  const ticket = typeof route.query.ticket === 'string' ? route.query.ticket : ''
  if (!ticket) {
    router.replace('/login?sso_error=exchange_failed')
    return
  }
  try {
    const { data } = await http.post<SessionResult>('/auth/sso/exchange', { ticket })
    auth.applySession(data)
    ElMessage.success(`已登录：${auth.username}（${auth.tenantId}）`)
    const next = typeof data.next === 'string' && data.next.startsWith('/') && !data.next.startsWith('//')
      ? data.next
      : '/chat'
    router.replace(next)
  } catch (e) {
    ElMessage.error(errorMessage(e))
    router.replace('/login?sso_error=exchange_failed')
  }
})
</script>

<style scoped>
.sso-callback {
  min-height: 100vh;
  display: grid;
  place-content: center;
  justify-items: center;
  gap: 14px;
  color: var(--kb-text-muted);
  background: var(--kb-bg);
}
</style>
