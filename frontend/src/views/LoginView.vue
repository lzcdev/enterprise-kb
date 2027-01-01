<template>
  <div class="login-page">
    <!-- 左侧品牌叙事：只在宽屏显示，移动端专注表单 -->
    <div class="brand-panel">
      <div class="brand-glow glow-1" />
      <div class="brand-glow glow-2" />
      <div class="brand-panel-inner">
        <div class="brand-logo">
          <div class="logo-mark">KB</div>
          <span>Enterprise RAG</span>
        </div>
        <div class="hero-copy">
          <div class="hero-badge"><span class="pulse-dot" /> 多租户企业知识库平台</div>
          <h1>让企业的知识<br /><span class="gradient-text">真正被用起来</span></h1>
          <p>上传文档即刻构建知识库，基于 RAG 的问答让每一次回答都有据可查、可溯源、可度量。</p>
        </div>
        <div class="feature-grid">
          <div class="feature-item">
            <div class="feature-icon"><el-icon><ChatDotRound /></el-icon></div>
            <div><b>智能问答</b><span>流式响应 · 引用溯源</span></div>
          </div>
          <div class="feature-item">
            <div class="feature-icon"><el-icon><FolderOpened /></el-icon></div>
            <div><b>知识管理</b><span>多格式解析 · 增量索引</span></div>
          </div>
          <div class="feature-item">
            <div class="feature-icon"><el-icon><DataAnalysis /></el-icon></div>
            <div><b>效果可观测</b><span>RAGAS 评测 · 反馈闭环</span></div>
          </div>
          <div class="feature-item">
            <div class="feature-icon"><el-icon><OfficeBuilding /></el-icon></div>
            <div><b>多租户隔离</b><span>JWT 鉴权 · 配置分层</span></div>
          </div>
        </div>
        <div class="brand-footer">Vue 3 · FastAPI · Qwen3-Embedding · RAGAS</div>
      </div>
    </div>

    <!-- 右侧登录表单 -->
    <div class="form-panel">
      <div class="form-card">
        <div class="form-heading">
          <h2>{{ mfaStep ? '两步验证' : '欢迎回来' }}</h2>
          <p v-if="!mfaStep">使用账号密码登录企业知识库控制台</p>
          <p v-else>账号已开启 MFA，请输入验证器中的 6 位动态码，或使用一次性恢复码</p>
        </div>

        <!-- 第一步：账号密码 -->
        <el-form v-if="!mfaStep" label-position="top" @submit.prevent="handleLogin">
          <el-form-item label="用户名">
            <el-input
              v-model="username" size="large" placeholder="请输入用户名"
              autocomplete="username" :prefix-icon="User"
            />
          </el-form-item>
          <el-form-item label="密码">
            <el-input
              v-model="password" type="password" show-password size="large"
              placeholder="请输入密码" autocomplete="current-password" :prefix-icon="Lock"
            />
          </el-form-item>
          <div v-if="passwordResetEnabled" class="forgot-row">
            <router-link to="/forgot-password" class="forgot-link">忘记密码？</router-link>
          </div>
          <el-alert
            type="info"
            :closable="false"
            show-icon
            class="demo-alert"
            title="演示环境（prototype 档）"
            description="内置演示账号：admin / admin123（管理员）、law_admin / admin123、startup_user / admin123。生产环境请用管理员账号或 scripts/create_user.py 创建账号。"
          />
          <el-button
            type="primary" size="large" class="submit-btn"
            :loading="loading" native-type="submit"
          >
            登录控制台 <el-icon><ArrowRight /></el-icon>
          </el-button>
          <template v-if="ssoEnabled">
            <div class="divider"><span>或</span></div>
            <el-button size="large" class="sso-btn" @click="handleSsoLogin">
              <el-icon><Key /></el-icon> {{ ssoLabel }}
            </el-button>
          </template>
        </el-form>

        <!-- 第二步：MFA 验证（动态码或恢复码） -->
        <el-form v-else label-position="top" @submit.prevent="submitMfa">
          <el-form-item label="验证码">
            <el-input
              v-model="mfaCode" size="large" placeholder="6 位动态码或恢复码"
              autocomplete="one-time-code" :prefix-icon="Lock"
            />
          </el-form-item>
          <el-button
            type="primary" size="large" class="submit-btn"
            :loading="loading" native-type="submit"
          >
            验证并登录 <el-icon><ArrowRight /></el-icon>
          </el-button>
          <el-button link class="back-link" @click="resetMfaStep">返回重新输入账号密码</el-button>
        </el-form>
        <div class="form-footer">演示项目 · 企业级多租户 RAG 实践</div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  ChatDotRound, FolderOpened, DataAnalysis, OfficeBuilding,
  User, Lock, ArrowRight, Key,
} from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const router = useRouter()
const route = useRoute()
const username = ref('')
const password = ref('')
const loading = ref(false)
const mfaStep = ref(false)
const mfaToken = ref('')
const mfaCode = ref('')
const ssoEnabled = ref(false)
const ssoLabel = ref('企业 SSO 登录')
const passwordResetEnabled = ref(false)

const apiBase = import.meta.env.VITE_API_BASE || '/api'

const redirect = computed(() => {
  const raw = route.query.redirect
  return typeof raw === 'string' && raw.startsWith('/') && !raw.startsWith('//') ? raw : '/chat'
})

const ssoLoginHref = computed(
  () => `${apiBase}/auth/sso/login?next=${encodeURIComponent(redirect.value)}`,
)

const ssoErrors: Record<string, string> = {
  provider_denied: 'IdP 授权被拒绝或已取消',
  invalid_state: 'SSO 登录状态校验失败，请重新发起登录',
  missing_code: 'IdP 未返回授权码',
  token_failed: 'SSO 身份校验未通过',
  account_conflict: 'SSO 账号映射冲突，请联系管理员',
  account_disabled: '账号或租户不可用，请联系管理员',
  exchange_failed: 'SSO 登录凭证已失效，请重新发起登录',
}

function finishLogin() {
  router.push(redirect.value)
  ElMessage.success(`已登录：${auth.username}（${auth.tenantId}）`)
}

async function handleLogin() {
  if (!username.value.trim() || !password.value) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  loading.value = true
  try {
    const result = await auth.login(username.value.trim(), password.value)
    password.value = ''
    if (result.mfaRequired) {
      mfaToken.value = result.mfaToken || ''
      mfaCode.value = ''
      mfaStep.value = true
      ElMessage.info('该账号已开启两步验证，请输入动态码')
      return
    }
    finishLogin()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    loading.value = false
  }
}

async function submitMfa() {
  if (!mfaCode.value.trim()) {
    ElMessage.warning('请输入验证码')
    return
  }
  loading.value = true
  try {
    await auth.verifyMfa(mfaToken.value, mfaCode.value.trim())
    mfaCode.value = ''
    mfaStep.value = false
    finishLogin()
  } catch (e) {
    mfaCode.value = ''
    ElMessage.error(errorMessage(e))
  } finally {
    loading.value = false
  }
}

function resetMfaStep() {
  mfaStep.value = false
  mfaToken.value = ''
  mfaCode.value = ''
}

function handleSsoLogin() {
  window.location.href = ssoLoginHref.value
}

onMounted(async () => {
  const err = route.query.sso_error
  if (typeof err === 'string' && err) {
    ElMessage.error(ssoErrors[err] || 'SSO 登录失败，请重试')
    router.replace({ path: '/login', query: route.query.redirect ? { redirect: route.query.redirect } : {} })
  }
  try {
    const { data } = await http.get('/auth/options')
    ssoEnabled.value = !!data.sso_enabled
    passwordResetEnabled.value = !!data.password_reset_enabled
    if (data.sso_provider) ssoLabel.value = `使用 ${data.sso_provider} 登录`
  } catch {
    ssoEnabled.value = false
    passwordResetEnabled.value = false
  }
})
</script>

<style scoped>
.login-page { min-height: 100vh; display: flex; background: var(--kb-surface); }

/* ---- 左侧品牌叙事 ---- */
.brand-panel {
  position: relative;
  flex: 1 1 55%;
  overflow: hidden;
  background: linear-gradient(150deg, #0f172a 0%, #1e1b4b 55%, #0f172a 100%);
  color: #fff;
  display: flex;
  align-items: center;
}
.brand-panel::after {
  content: '';
  position: absolute; inset: 0;
  background-image:
    linear-gradient(rgba(255,255,255,0.025) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,0.025) 1px, transparent 1px);
  background-size: 44px 44px;
  mask-image: radial-gradient(ellipse at 30% 40%, #000 0%, transparent 75%);
}
.brand-glow { position: absolute; border-radius: 50%; filter: blur(80px); opacity: 0.5; }
.glow-1 { width: 420px; height: 420px; background: #4f46e5; top: -120px; left: -80px; }
.glow-2 { width: 360px; height: 360px; background: #a855f7; bottom: -140px; right: -60px; opacity: 0.35; }
.brand-panel-inner {
  position: relative; z-index: 2;
  width: 100%; max-width: 620px;
  margin: 0 auto; padding: 48px 56px;
}
.brand-logo { display: flex; align-items: center; gap: 12px; font-weight: 600; font-size: 14px; letter-spacing: 0.04em; color: #e2e8f0; }
.logo-mark {
  width: 42px; height: 42px; border-radius: 12px;
  background: var(--kb-gradient-brand);
  display: grid; place-items: center;
  font-weight: 800; font-size: 15px; letter-spacing: -0.03em;
  box-shadow: 0 6px 20px rgba(99, 102, 241, 0.45);
}
.hero-copy { margin: 64px 0 48px; }
.hero-badge {
  display: inline-flex; align-items: center; gap: 8px;
  padding: 6px 14px;
  background: rgba(99, 102, 241, 0.16);
  border: 1px solid rgba(129, 140, 248, 0.3);
  border-radius: 999px;
  color: #c7d2fe; font-size: 12px; font-weight: 500;
}
.hero-copy h1 { font-size: 44px; line-height: 1.22; margin: 22px 0 16px; font-weight: 750; letter-spacing: -0.03em; }
.gradient-text { background: linear-gradient(90deg, #818cf8, #c084fc); -webkit-background-clip: text; background-clip: text; color: transparent; }
.hero-copy p { color: #94a3b8; font-size: 15px; line-height: 1.8; max-width: 460px; margin: 0; }
.feature-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 18px 24px; max-width: 500px; }
.feature-item { display: flex; align-items: center; gap: 12px; }
.feature-icon {
  width: 40px; height: 40px; flex-shrink: 0;
  border-radius: 11px;
  background: rgba(255,255,255,0.06);
  border: 1px solid rgba(255,255,255,0.1);
  display: grid; place-items: center;
  color: #a5b4fc; font-size: 18px;
}
.feature-item b { display: block; font-size: 13px; color: #f1f5f9; font-weight: 600; }
.feature-item span { display: block; font-size: 11px; color: #64748b; margin-top: 3px; }
.brand-footer { margin-top: 56px; color: #475569; font-size: 11px; letter-spacing: 0.03em; }
.pulse-dot {
  width: 7px; height: 7px; border-radius: 50%;
  background: var(--kb-success);
  box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.6);
  animation: pulse 2s infinite;
}
@keyframes pulse {
  70% { box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
  100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
}

/* ---- 右侧表单 ---- */
.form-panel {
  flex: 1 1 45%;
  display: grid;
  place-items: center;
  padding: 40px;
  background: var(--kb-bg);
}
.form-card { width: 100%; max-width: 400px; }
.form-heading { margin-bottom: 32px; }
.form-heading h2 { font-size: 28px; font-weight: 700; letter-spacing: -0.03em; margin: 0 0 8px; }
.form-heading p { color: var(--kb-text-muted); font-size: 14px; margin: 0; }
.demo-alert { margin-bottom: 24px; }
.forgot-row { display: flex; justify-content: flex-end; margin: -10px 0 16px; }
.forgot-link { font-size: 13px; color: var(--kb-primary); text-decoration: none; }
.forgot-link:hover { text-decoration: underline; }
.submit-btn {
  width: 100%; height: 46px;
  font-size: 15px; font-weight: 600;
  background: var(--kb-gradient-brand);
  border: none;
  box-shadow: var(--kb-shadow-glow);
  display: flex; align-items: center; justify-content: center; gap: 8px;
}
.submit-btn:hover { filter: brightness(1.08); }
.divider {
  display: flex; align-items: center; gap: 12px;
  margin: 18px 0 14px;
  color: var(--kb-text-faint); font-size: 12px;
}
.divider::before, .divider::after {
  content: ''; flex: 1; height: 1px; background: var(--kb-border);
}
.sso-btn {
  width: 100%; height: 44px;
  display: flex; align-items: center; justify-content: center; gap: 8px;
}
.back-link { margin-top: 12px; width: 100%; }
.form-footer { text-align: center; color: var(--kb-text-faint); font-size: 11px; margin-top: 24px; }

@media (max-width: 1024px) {
  .brand-panel { display: none; }
  .form-panel { flex-basis: 100%; }
}
</style>
