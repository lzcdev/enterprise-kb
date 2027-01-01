<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h1 class="page-title">账号管理</h1>
        <p class="page-subtitle">账号与角色：账号可来自本地密码或企业 SSO；停用 / 重置密码 / 重置 MFA 后旧 token 立即失效</p>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="load">刷新</el-button>
        <el-button type="primary" :icon="Plus" :disabled="!auth.isAdmin" @click="openCreate">新建账号</el-button>
      </div>
    </div>

    <el-alert
      v-if="!auth.isAdmin" type="warning" :closable="false" show-icon
      title="当前为普通用户角色，账号管理接口需要管理员权限。"
      class="notice"
    />
    <el-alert
      v-else type="info" :closable="false" show-icon
      title="生产环境不预置默认口令"
      description="prototype 档内置演示账号（admin / admin123）；生产档账号落 PostgreSQL，首次部署用 scripts/create_user.py --username admin --role admin 创建管理员。"
      class="notice"
    />

    <div class="kb-card">
      <div v-if="error" class="error-text">{{ error }}</div>
      <el-table :data="users" v-loading="loading" stripe empty-text="暂无账号">
        <el-table-column prop="username" label="用户名" min-width="140" />
        <el-table-column prop="tenant_id" label="租户" min-width="110" />
        <el-table-column label="邮箱" min-width="190">
          <template #default="{ row }">
            <template v-if="row.email">
              <span>{{ row.email }}</span>
              <el-tag
                v-if="row.email_verified" type="success" size="small"
                effect="plain" round class="ml-tag"
              >已验证</el-tag>
            </template>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="登录方式" width="100">
          <template #default="{ row }">
            <el-tag size="small" effect="plain" round>
              {{ row.auth_source === 'oidc' ? 'SSO' : '本地密码' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="角色" width="100">
          <template #default="{ row }">
            <el-tag :type="row.role === 'admin' ? 'warning' : 'info'" size="small" effect="light" round>
              {{ row.role === 'admin' ? '管理员' : '普通用户' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="row.status === 'active' ? 'success' : 'danger'" size="small" effect="light" round>
              {{ row.status === 'active' ? '启用' : '已停用' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="MFA" width="90">
          <template #default="{ row }">
            <el-tag :type="row.mfa_enabled ? 'success' : 'info'" size="small" effect="light" round>
              {{ row.mfa_enabled ? '已开启' : '未开启' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" min-width="150">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="290" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="toggleStatus(row)">
              {{ row.status === 'active' ? '停用' : '启用' }}
            </el-button>
            <el-button link type="primary" size="small" @click="toggleRole(row)">切换角色</el-button>
            <el-button v-if="row.auth_source !== 'oidc'" link type="warning" size="small" @click="openReset(row)">重置密码</el-button>
            <el-button v-if="row.mfa_enabled" link type="danger" size="small" @click="resetMfa(row)">重置 MFA</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 新建账号 -->
    <el-dialog v-model="createOpen" title="新建账号" width="440px">
      <el-form label-position="top">
        <el-form-item label="用户名">
          <el-input v-model="form.username" placeholder="3-32 位字母 / 数字 / _ . -" autocomplete="off" />
        </el-form-item>
        <el-form-item label="初始密码">
          <el-input v-model="form.password" type="password" show-password
                    placeholder="至少 8 位，不包含用户名" autocomplete="new-password" />
        </el-form-item>
        <el-form-item label="邮箱（可选，用于找回密码）">
          <el-input v-model="form.email" placeholder="name@example.com" autocomplete="off" />
        </el-form-item>
        <el-form-item label="所属租户">
          <el-select v-model="form.tenant_id" style="width: 100%">
            <el-option v-for="t in tenants" :key="t" :label="t" :value="t" />
          </el-select>
        </el-form-item>
        <el-form-item label="角色">
          <el-radio-group v-model="form.role">
            <el-radio-button value="user">普通用户</el-radio-button>
            <el-radio-button value="admin">管理员</el-radio-button>
          </el-radio-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createOpen = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitCreate">创建</el-button>
      </template>
    </el-dialog>

    <!-- 重置密码 -->
    <el-dialog v-model="resetOpen" :title="`重置密码：${resetTarget}`" width="420px">
      <el-form label-position="top">
        <el-form-item label="新密码">
          <el-input v-model="resetPassword" type="password" show-password
                    placeholder="至少 8 位，不包含用户名" autocomplete="new-password" />
        </el-form-item>
      </el-form>
      <div class="dialog-hint">重置后该账号已签发的 token 立即失效，需要用新密码重新登录。</div>
      <template #footer>
        <el-button @click="resetOpen = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitReset">确认重置</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Refresh } from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

interface Account {
  username: string
  tenant_id: string
  role: 'user' | 'admin'
  status: 'active' | 'disabled'
  auth_source?: 'local' | 'oidc'
  mfa_enabled?: boolean
  email?: string
  email_verified?: boolean
  created_at: number
  updated_at: number
}

const auth = useAuthStore()
const users = ref<Account[]>([])
const tenants = ref<string[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref('')

const createOpen = ref(false)
const form = reactive({
  username: '', password: '', email: '', tenant_id: 'default', role: 'user' as 'user' | 'admin',
})

const resetOpen = ref(false)
const resetTarget = ref('')
const resetPassword = ref('')

function formatTime(ts: number) {
  if (!ts) return '—'
  return new Date(ts * 1000).toLocaleString()
}

async function load() {
  error.value = ''
  if (!auth.isAdmin) {
    users.value = []
    return
  }
  loading.value = true
  try {
    const [u, t] = await Promise.all([
      http.get('/users'),
      http.get('/tenants'),
    ])
    users.value = u.data.users || []
    tenants.value = t.data.tenants || []
  } catch (e) {
    error.value = errorMessage(e)
  } finally {
    loading.value = false
  }
}

function openCreate() {
  form.username = ''
  form.password = ''
  form.email = ''
  form.tenant_id = tenants.value[0] || 'default'
  form.role = 'user'
  createOpen.value = true
}

async function submitCreate() {
  saving.value = true
  try {
    await http.post('/users', { ...form })
    ElMessage.success(`已创建账号：${form.username}`)
    createOpen.value = false
    await load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function toggleStatus(row: Account) {
  const action = row.status === 'active' ? '停用' : '启用'
  try {
    await ElMessageBox.confirm(`确认${action}账号 ${row.username}？`, '确认', { type: 'warning' })
  } catch {
    return
  }
  try {
    await http.patch(`/users/${encodeURIComponent(row.username)}`, {
      status: row.status === 'active' ? 'disabled' : 'active',
    })
    ElMessage.success(`已${action} ${row.username}`)
    await load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

async function toggleRole(row: Account) {
  const next = row.role === 'admin' ? 'user' : 'admin'
  try {
    await ElMessageBox.confirm(
      `将 ${row.username} 的角色改为「${next === 'admin' ? '管理员' : '普通用户'}」？`,
      '切换角色', { type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await http.patch(`/users/${encodeURIComponent(row.username)}`, { role: next })
    ElMessage.success('角色已更新')
    await load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

function openReset(row: Account) {
  resetTarget.value = row.username
  resetPassword.value = ''
  resetOpen.value = true
}

async function submitReset() {
  saving.value = true
  try {
    await http.post(
      `/users/${encodeURIComponent(resetTarget.value)}/reset-password`,
      { new_password: resetPassword.value },
    )
    ElMessage.success('密码已重置，旧 token 已失效')
    resetOpen.value = false
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    saving.value = false
  }
}

async function resetMfa(row: Account) {
  try {
    await ElMessageBox.confirm(
      `确认重置 ${row.username} 的 MFA 绑定？该账号的验证器与恢复码将全部失效，旧 token 同时失效。`,
      '重置 MFA', { type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await http.post(`/users/${encodeURIComponent(row.username)}/reset-mfa`)
    ElMessage.success(`已重置 ${row.username} 的 MFA`)
    await load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

onMounted(load)
</script>

<style scoped>
.header-actions { display: flex; gap: 8px; }
.notice { margin-bottom: 16px; }
.error-text { color: var(--kb-danger, #ef4444); margin-bottom: 12px; font-size: 13px; }
.dialog-hint { color: var(--kb-text-muted); font-size: 12px; line-height: 1.7; }
.ml-tag { margin-left: 6px; }
.muted { color: var(--kb-text-faint); }
</style>
