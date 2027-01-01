<template>
  <div class="auth-page">
    <div class="auth-card kb-card">
      <div class="brand-line">
        <div class="logo-mark">KB</div>
        <span>企业知识库</span>
      </div>
      <div class="status-icon" :class="state">
        <el-icon v-if="state === 'pending'" class="is-loading"><Loading /></el-icon>
        <el-icon v-else-if="state === 'ok'"><CircleCheck /></el-icon>
        <el-icon v-else><CircleClose /></el-icon>
      </div>
      <h2>{{ title }}</h2>
      <p class="sub">{{ message }}</p>
      <el-button type="primary" size="large" class="submit-btn" @click="goBack">
        {{ loggedIn ? '查看账号安全' : '去登录' }}
      </el-button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { CircleCheck, CircleClose, Loading } from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const state = ref<'pending' | 'ok' | 'failed'>('pending')
const message = ref('正在验证邮箱，请稍候…')

const loggedIn = computed(() => auth.isLoggedIn)
const title = computed(() => {
  if (state.value === 'ok') return '邮箱验证成功'
  if (state.value === 'failed') return '邮箱验证失败'
  return '正在验证邮箱'
})

onMounted(async () => {
  const token = typeof route.query.token === 'string' ? route.query.token : ''
  if (!token) {
    state.value = 'failed'
    message.value = '验证链接缺少令牌，请到「账号安全」重新发送验证邮件。'
    return
  }
  try {
    const { data } = await http.post('/auth/email/verify', { token })
    state.value = 'ok'
    message.value = `${data.email || '邮箱'} 已完成验证。`
  } catch (e) {
    state.value = 'failed'
    message.value = errorMessage(e)
  }
})

function goBack() {
  router.push(auth.isLoggedIn ? '/security' : '/login')
}
</script>

<style scoped>
.auth-page {
  min-height: 100vh;
  display: grid;
  place-items: center;
  padding: 32px;
  background: var(--kb-bg);
}
.auth-card { width: 100%; max-width: 420px; padding: 36px 34px; text-align: center; }
.brand-line {
  display: flex; align-items: center; gap: 10px; justify-content: center;
  font-size: 13px; font-weight: 600; color: var(--kb-text-muted);
  margin-bottom: 26px;
}
.logo-mark {
  width: 36px; height: 36px; border-radius: 10px;
  background: var(--kb-gradient-brand);
  display: grid; place-items: center;
  color: #fff; font-weight: 800; font-size: 13px;
}
.status-icon {
  width: 56px; height: 56px; margin: 0 auto 18px;
  border-radius: 50%; display: grid; place-items: center;
  font-size: 28px;
  background: var(--kb-surface);
  color: var(--kb-primary);
}
.status-icon.ok { background: #ecfdf5; color: var(--kb-success); }
.status-icon.failed { background: #fef2f2; color: var(--kb-danger, #ef4444); }
h2 { font-size: 22px; font-weight: 700; margin: 0 0 10px; }
.sub { color: var(--kb-text-muted); font-size: 13px; line-height: 1.7; margin: 0 0 24px; word-break: break-word; }
.submit-btn {
  width: 100%; height: 44px; font-size: 15px; font-weight: 600;
  background: var(--kb-gradient-brand); border: none;
  box-shadow: var(--kb-shadow-glow);
}
</style>
