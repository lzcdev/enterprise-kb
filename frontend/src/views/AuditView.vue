<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h1 class="page-title">审计日志</h1>
        <p class="page-subtitle">登录、改密、MFA、SSO、账号管理与令牌刷新等安全事件（只读，最新在前）</p>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="load">刷新</el-button>
      </div>
    </div>

    <el-alert
      v-if="!auth.isAdmin" type="warning" :closable="false" show-icon
      title="审计日志仅管理员可查看"
      class="notice"
    />

    <div class="kb-card">
      <div class="filters">
        <el-select
          v-model="filters.action" clearable placeholder="全部事件"
          style="width: 190px" @change="reload"
        >
          <el-option v-for="(label, key) in actionLabels" :key="key" :label="label" :value="key" />
        </el-select>
        <el-select
          v-model="filters.outcome" clearable placeholder="全部结果"
          style="width: 130px" @change="reload"
        >
          <el-option label="成功" value="success" />
          <el-option label="失败" value="failure" />
          <el-option label="拒绝" value="denied" />
        </el-select>
        <el-input
          v-model="filters.actor" clearable placeholder="发起人"
          style="width: 140px" @keyup.enter="reload"
        />
        <el-input
          v-model="filters.target" clearable placeholder="目标账号"
          style="width: 140px" @keyup.enter="reload"
        />
        <el-button type="primary" @click="reload">查询</el-button>
      </div>

      <div v-if="error" class="error-text">{{ error }}</div>
      <el-table :data="logs" v-loading="loading" stripe empty-text="暂无审计记录">
        <el-table-column label="时间" min-width="170">
          <template #default="{ row }">{{ formatTime(row.ts) }}</template>
        </el-table-column>
        <el-table-column label="事件" min-width="160">
          <template #default="{ row }">
            <el-tag :type="outcomeType(row.outcome)" size="small" effect="light" round>
              {{ actionLabels[row.action] || row.action }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="结果" width="80">
          <template #default="{ row }">{{ outcomeLabel(row.outcome) }}</template>
        </el-table-column>
        <el-table-column prop="actor" label="发起人" min-width="110" />
        <el-table-column prop="target" label="对象" min-width="110" />
        <el-table-column prop="tenant_id" label="租户" min-width="100" />
        <el-table-column prop="ip" label="IP" min-width="120" />
        <el-table-column label="详情" min-width="220">
          <template #default="{ row }">{{ detailText(row.detail) }}</template>
        </el-table-column>
      </el-table>

      <div class="pager">
        <el-button size="small" :disabled="page <= 1" @click="prev">上一页</el-button>
        <span class="pager-info">第 {{ page }} 页 · 本页 {{ logs.length }} 条</span>
        <el-button size="small" :disabled="logs.length < pageSize" @click="next">下一页</el-button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

interface AuditRow {
  ts: number
  action: string
  actor: string
  target: string
  tenant_id: string
  ip: string
  outcome: string
  detail: Record<string, unknown>
}

const auth = useAuthStore()
const logs = ref<AuditRow[]>([])
const loading = ref(false)
const error = ref('')
const page = ref(1)
const pageSize = 20

const filters = reactive({ action: '', outcome: '', actor: '', target: '' })

const actionLabels: Record<string, string> = {
  login_success: '登录成功',
  login_failed: '登录失败',
  login_mfa_challenge: 'MFA 二次验证挑战',
  mfa_verify_failed: 'MFA 验证失败',
  mfa_setup_started: '开始绑定 MFA',
  mfa_enabled: '启用 MFA',
  mfa_disabled: '关闭 MFA',
  mfa_disable_failed: '关闭 MFA 失败',
  mfa_reset_by_admin: '管理员重置 MFA',
  token_refreshed: '刷新令牌',
  refresh_failed: '刷新令牌失败',
  refresh_reuse_detected: '刷新令牌重放',
  logout: '退出登录',
  password_changed: '修改密码',
  password_change_failed: '修改密码失败',
  password_reset_requested: '申请重置密码',
  password_reset_failed: '重置密码失败',
  password_reset_completed: '完成重置密码',
  password_reset_by_admin: '管理员重置密码',
  email_changed: '修改邮箱',
  email_verification_requested: '发送验证邮件',
  email_verified: '邮箱验证通过',
  email_verify_failed: '邮箱验证失败',
  user_created: '创建账号',
  user_updated: '修改账号',
  sso_login_success: 'SSO 登录成功',
  sso_login_failed: 'SSO 登录失败',
}

function formatTime(ts: number) {
  if (!ts) return '—'
  return new Date(ts * 1000).toLocaleString()
}

function outcomeType(outcome: string) {
  if (outcome === 'success') return 'success'
  if (outcome === 'denied') return 'warning'
  return 'danger'
}

function outcomeLabel(outcome: string) {
  if (outcome === 'success') return '成功'
  if (outcome === 'denied') return '拒绝'
  return '失败'
}

function detailText(detail: Record<string, unknown>) {
  if (!detail) return '—'
  const parts = Object.entries(detail)
    .filter(([, v]) => v !== '' && v !== null && v !== undefined)
    .map(([k, v]) => `${k}=${v}`)
  return parts.length ? parts.join(' · ') : '—'
}

async function load() {
  error.value = ''
  if (!auth.isAdmin) {
    logs.value = []
    return
  }
  loading.value = true
  try {
    const params: Record<string, string | number> = {
      limit: pageSize,
      offset: (page.value - 1) * pageSize,
    }
    for (const key of ['action', 'outcome', 'actor', 'target'] as const) {
      if (filters[key]) params[key] = filters[key].trim()
    }
    const { data } = await http.get('/audit/logs', { params })
    logs.value = data.logs || []
  } catch (e) {
    error.value = errorMessage(e)
  } finally {
    loading.value = false
  }
}

function reload() {
  page.value = 1
  load()
}

function prev() {
  if (page.value > 1) {
    page.value -= 1
    load()
  }
}

function next() {
  if (logs.value.length === pageSize) {
    page.value += 1
    load()
  }
}

onMounted(load)
</script>

<style scoped>
.header-actions { display: flex; gap: 8px; }
.notice { margin-bottom: 16px; }
.filters { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 16px; align-items: center; }
.error-text { color: var(--kb-danger, #ef4444); margin-bottom: 12px; font-size: 13px; }
.pager { display: flex; align-items: center; justify-content: flex-end; gap: 12px; margin-top: 16px; }
.pager-info { font-size: 12px; color: var(--kb-text-muted); }
</style>
