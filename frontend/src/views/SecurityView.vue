<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h1 class="page-title">账号安全</h1>
        <p class="page-subtitle">管理当前账号的两步验证（MFA）：TOTP 动态码 + 一次性恢复码</p>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="load">刷新</el-button>
      </div>
    </div>

    <div class="kb-card security-card">
      <div class="info-row">
        <div>
          <div class="label">账号</div>
          <div class="value">
            {{ me.username || '—' }}
            <el-tag size="small" effect="plain" round class="ml">{{ me.tenant_id }}</el-tag>
          </div>
        </div>
        <div>
          <div class="label">角色</div>
          <div class="value">{{ me.role === 'admin' ? '管理员' : '普通用户' }}</div>
        </div>
        <div>
          <div class="label">登录方式</div>
          <div class="value">{{ me.auth_source === 'oidc' ? '企业 SSO' : '账号密码' }}</div>
        </div>
        <div>
          <div class="label">MFA</div>
          <div class="value">
            <el-tag v-if="me.mfa_enabled" type="success" size="small" effect="light" round>已开启</el-tag>
            <el-tag v-else type="info" size="small" effect="light" round>未开启</el-tag>
          </div>
        </div>
      </div>
    </div>

    <div class="kb-card">
      <h3 class="card-title">两步验证（TOTP）</h3>
      <el-alert
        v-if="me.auth_source && me.auth_source !== 'local'"
        type="info" :closable="false" show-icon
        title="SSO 账号的多因素认证由企业 IdP 管理"
        description="当前账号通过企业 SSO 登录，MFA 策略（密码 + OTP、推送确认、WebAuthn 等）在 IdP 侧配置。"
      />
      <template v-else>
        <p class="hint">
          开启后登录需要输入验证器 App（Google Authenticator / Microsoft Authenticator / 1Password 等）生成的 6 位动态码。
          启用或关闭 MFA 会让当前账号已签发的其它 token 全部失效。
        </p>
        <div class="actions">
          <el-button v-if="!me.mfa_enabled" type="primary" :loading="busy" @click="startSetup">
            开启 MFA
          </el-button>
          <el-button v-else type="danger" plain :loading="busy" @click="disableOpen = true">
            关闭 MFA
          </el-button>
        </div>
      </template>
    </div>

    <!-- 绑定验证器 -->
    <el-dialog v-model="setupOpen" title="绑定验证器" width="460px" @closed="resetSetup">
      <div class="setup-steps">
        <p class="step">1. 把下面的密钥添加到验证器 App：</p>
        <div class="secret-box">{{ setup.secret }}</div>
        <a :href="setup.otpauth_uri" class="otpauth-link">在验证器中打开 otpauth 链接</a>
        <p class="step">2. 输入验证器当前显示的 6 位验证码完成绑定：</p>
        <el-input
          v-model="setupCode" maxlength="6" placeholder="6 位动态码"
          autocomplete="one-time-code" @keyup.enter="confirmEnable"
        />
      </div>
      <template #footer>
        <el-button @click="setupOpen = false">取消</el-button>
        <el-button type="primary" :loading="busy" @click="confirmEnable">确认开启</el-button>
      </template>
    </el-dialog>

    <!-- 恢复码（仅展示一次） -->
    <el-dialog v-model="recoveryOpen" title="请保存恢复码" width="460px">
      <el-alert
        type="warning" :closable="false" show-icon
        title="恢复码只显示这一次：验证器丢失时用它登录，每个码只能使用一次。"
      />
      <div class="recovery-grid">
        <code v-for="c in recoveryCodes" :key="c">{{ c }}</code>
      </div>
      <template #footer>
        <el-button type="primary" @click="recoveryOpen = false">我已保存</el-button>
      </template>
    </el-dialog>

    <!-- 关闭 MFA -->
    <el-dialog v-model="disableOpen" title="关闭 MFA" width="420px">
      <el-form label-position="top">
        <el-form-item label="当前密码">
          <el-input v-model="disableForm.password" type="password" show-password autocomplete="current-password" />
        </el-form-item>
        <el-form-item label="当前动态码或恢复码">
          <el-input v-model="disableForm.code" placeholder="6 位动态码 / 恢复码" autocomplete="one-time-code" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="disableOpen = false">取消</el-button>
        <el-button type="danger" :loading="busy" @click="confirmDisable">确认关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh } from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

interface Me {
  username: string
  tenant_id: string
  role: string
  auth_source?: string
  mfa_enabled?: boolean
}

interface SetupResult {
  secret: string
  otpauth_uri: string
}

interface EnableResult {
  access_token: string
  recovery_codes: string[]
}

const auth = useAuthStore()
const me = reactive<Me>({ username: '', tenant_id: '', role: 'user', auth_source: '', mfa_enabled: false })
const busy = ref(false)
const setupOpen = ref(false)
const setup = reactive({ secret: '', otpauth_uri: '' })
const setupCode = ref('')
const recoveryOpen = ref(false)
const recoveryCodes = ref<string[]>([])
const disableOpen = ref(false)
const disableForm = reactive({ password: '', code: '' })

async function load() {
  try {
    const { data } = await http.get<Me>('/auth/me')
    Object.assign(me, data)
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function startSetup() {
  busy.value = true
  try {
    const { data } = await http.post<SetupResult>('/auth/mfa/setup')
    setup.secret = data.secret
    setup.otpauth_uri = data.otpauth_uri
    setupCode.value = ''
    setupOpen.value = true
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    busy.value = false
  }
}

function resetSetup() {
  setup.secret = ''
  setup.otpauth_uri = ''
  setupCode.value = ''
}

async function confirmEnable() {
  if (!setupCode.value.trim()) {
    ElMessage.warning('请输入验证码')
    return
  }
  busy.value = true
  try {
    const { data } = await http.post<EnableResult>('/auth/mfa/enable', { code: setupCode.value.trim() })
    auth.updateToken(data.access_token)
    setupOpen.value = false
    recoveryCodes.value = data.recovery_codes
    recoveryOpen.value = true
    me.mfa_enabled = true
    ElMessage.success('MFA 已开启')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    busy.value = false
  }
}

async function confirmDisable() {
  if (!disableForm.password || !disableForm.code) {
    ElMessage.warning('请输入密码和验证码')
    return
  }
  busy.value = true
  try {
    const { data } = await http.post<{ access_token: string }>('/auth/mfa/disable', {
      password: disableForm.password,
      code: disableForm.code,
    })
    auth.updateToken(data.access_token)
    disableOpen.value = false
    disableForm.password = ''
    disableForm.code = ''
    me.mfa_enabled = false
    ElMessage.success('MFA 已关闭')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.security-card { margin-bottom: 18px; }
.info-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
}
.label { font-size: 12px; color: var(--kb-text-muted); margin-bottom: 6px; }
.value { font-size: 14px; font-weight: 600; display: flex; align-items: center; }
.ml { margin-left: 6px; }
.card-title { margin: 0 0 12px; font-size: 15px; font-weight: 650; }
.hint { color: var(--kb-text-muted); font-size: 13px; line-height: 1.7; margin: 0 0 16px; }
.actions { display: flex; gap: 10px; }
.step { font-size: 13px; color: var(--kb-text-muted); margin: 12px 0 8px; }
.step:first-child { margin-top: 0; }
.secret-box {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 14px;
  letter-spacing: 0.06em;
  word-break: break-all;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px dashed var(--kb-border);
  background: var(--kb-surface);
  user-select: all;
}
.otpauth-link { display: inline-block; margin-top: 8px; font-size: 12px; color: var(--kb-primary); }
.recovery-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  margin-top: 14px;
}
.recovery-grid code {
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--kb-surface);
  border: 1px solid var(--kb-border);
  text-align: center;
  font-size: 13px;
  letter-spacing: 0.04em;
}
@media (max-width: 768px) {
  .info-row { grid-template-columns: 1fr 1fr; }
}
</style>
