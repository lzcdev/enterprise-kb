<template>
  <div class="auth-page">
    <div class="auth-card kb-card">
      <div class="brand-line">
        <div class="logo-mark">KB</div>
        <span>企业知识库</span>
      </div>

      <!-- 申请重置：输入用户名或邮箱 -->
      <template v-if="mode === 'request'">
        <h2>找回密码</h2>
        <p class="sub">输入用户名或邮箱，我们会发送一封带重置链接的邮件</p>
        <el-form label-position="top" @submit.prevent="submitRequest">
          <el-form-item label="用户名或邮箱">
            <el-input
              v-model="identifier" size="large" placeholder="例如 admin 或 name@example.com"
              autocomplete="username" :prefix-icon="User" @keyup.enter="submitRequest"
            />
          </el-form-item>
          <el-button
            type="primary" size="large" class="submit-btn"
            :loading="loading" native-type="submit"
          >
            发送重置邮件
          </el-button>
        </el-form>
        <el-alert
          v-if="sent"
          type="success" :closable="false" show-icon class="msg"
          :title="sentMessage"
          description="为保护账号安全，无论该账号是否存在都会返回同样的提示。"
        />
      </template>

      <!-- 设置新密码：从邮件链接进入，token 在 query 里 -->
      <template v-else>
        <h2>设置新密码</h2>
        <p class="sub">请输入新密码（至少 8 位，不能包含用户名，不能是常见弱口令）</p>
        <el-alert
          v-if="!token"
          type="warning" :closable="false" show-icon class="msg"
          title="链接缺少重置令牌"
          description="请重新申请找回密码，或直接返回登录页。"
        />
        <el-form v-else label-position="top" @submit.prevent="submitReset">
          <el-form-item label="新密码">
            <el-input
              v-model="newPassword" type="password" show-password size="large"
              placeholder="请输入新密码" autocomplete="new-password" :prefix-icon="Lock"
            />
          </el-form-item>
          <el-form-item label="确认新密码">
            <el-input
              v-model="confirmPassword" type="password" show-password size="large"
              placeholder="请再次输入新密码" autocomplete="new-password" :prefix-icon="Lock"
              @keyup.enter="submitReset"
            />
          </el-form-item>
          <el-button
            type="primary" size="large" class="submit-btn"
            :loading="loading" native-type="submit"
          >
            重置密码
          </el-button>
        </el-form>
        <el-alert
          v-if="done"
          type="success" :closable="false" show-icon class="msg"
          title="密码已重置"
          description="所有旧会话已失效，正在跳转到登录页…"
        />
      </template>

      <div class="back">
        <router-link to="/login">返回登录</router-link>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { User, Lock } from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'

const route = useRoute()
const router = useRouter()
const mode = computed(() => (route.name === 'reset-password' ? 'reset' : 'request'))
const token = computed(() => (typeof route.query.token === 'string' ? route.query.token : ''))

const identifier = ref('')
const loading = ref(false)
const sent = ref(false)
const sentMessage = ref('如果账号存在且已绑定邮箱，重置邮件已发送，请查收')

const newPassword = ref('')
const confirmPassword = ref('')
const done = ref(false)

async function submitRequest() {
  if (!identifier.value.trim()) {
    ElMessage.warning('请输入用户名或邮箱')
    return
  }
  loading.value = true
  try {
    const { data } = await http.post('/auth/forgot-password', {
      identifier: identifier.value.trim(),
    })
    sentMessage.value = data.message || sentMessage.value
    sent.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    loading.value = false
  }
}

async function submitReset() {
  if (!newPassword.value) {
    ElMessage.warning('请输入新密码')
    return
  }
  if (newPassword.value !== confirmPassword.value) {
    ElMessage.warning('两次输入的密码不一致')
    return
  }
  loading.value = true
  try {
    await http.post('/auth/reset-password', {
      token: token.value,
      new_password: newPassword.value,
    })
    done.value = true
    ElMessage.success('密码已重置，请使用新密码登录')
    setTimeout(() => router.push('/login'), 1200)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    loading.value = false
  }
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
.auth-card { width: 100%; max-width: 420px; padding: 36px 34px; }
.brand-line {
  display: flex; align-items: center; gap: 10px;
  font-size: 13px; font-weight: 600; color: var(--kb-text-muted);
  margin-bottom: 26px;
}
.logo-mark {
  width: 36px; height: 36px; border-radius: 10px;
  background: var(--kb-gradient-brand);
  display: grid; place-items: center;
  color: #fff; font-weight: 800; font-size: 13px;
  box-shadow: 0 4px 14px rgba(99, 102, 241, 0.4);
}
h2 { font-size: 24px; font-weight: 700; letter-spacing: -0.02em; margin: 0 0 8px; }
.sub { color: var(--kb-text-muted); font-size: 13px; line-height: 1.7; margin: 0 0 22px; }
.submit-btn {
  width: 100%; height: 44px; font-size: 15px; font-weight: 600;
  background: var(--kb-gradient-brand); border: none;
  box-shadow: var(--kb-shadow-glow);
}
.submit-btn:hover { filter: brightness(1.08); }
.msg { margin-top: 18px; }
.back { text-align: center; margin-top: 20px; font-size: 13px; }
.back a { color: var(--kb-primary); text-decoration: none; }
.back a:hover { text-decoration: underline; }
</style>
