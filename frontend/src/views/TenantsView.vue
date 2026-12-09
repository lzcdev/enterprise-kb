<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h1 class="page-title">租户与配置</h1>
        <p class="page-subtitle">四层配置覆盖链：全局 → 租户 → 文档类型 → 文档 · sources 显示每个参数的最终来源</p>
      </div>
      <el-button :icon="Refresh" @click="load">刷新</el-button>
    </div>

    <el-alert
      v-if="!auth.isAdmin" type="warning" :closable="false" show-icon
      title="当前为普通用户角色，租户管理接口需要管理员权限。"
      class="permission-alert"
    />

    <el-row :gutter="16">
      <el-col :xs="24" :sm="24" :md="8">
        <div class="kb-card tenant-panel">
          <div class="panel-header">
            <el-icon><OfficeBuilding /></el-icon>
            已注册租户
            <span class="count-badge">{{ tenants.length }}</span>
          </div>
          <div v-if="error" class="muted error-text">{{ error }}</div>
          <div class="tenant-list">
            <button
              v-for="t in tenants" :key="t" class="tenant-item"
              :class="{ active: t === selected }" @click="select(t)"
            >
              <span class="tenant-avatar">{{ t.slice(0, 1).toUpperCase() }}</span>
              <span class="tenant-name">{{ t }}</span>
              <el-icon v-if="t === selected" class="check"><Select /></el-icon>
            </button>
          </div>
          <div class="panel-hint">
            <el-icon><InfoFilled /></el-icon>
            选择一个租户查看其最终生效配置
          </div>
        </div>
      </el-col>

      <el-col :xs="24" :sm="24" :md="16">
        <div class="kb-card config-panel">
          <div class="panel-header">
            <div class="config-header-left">
              <el-icon><Setting /></el-icon>
              生效配置
              <el-tag v-if="selected" size="small" effect="plain" round>{{ selected }}</el-tag>
            </div>
            <el-select v-model="sourceType" size="small" style="width: 110px">
              <el-option v-for="s in ['pdf', 'docx', 'md', 'txt']" :key="s" :label="s.toUpperCase()" :value="s" />
            </el-select>
          </div>

          <template v-if="config">
            <div class="config-intro">
              <div v-for="(count, layer) in layerCounts" :key="layer" class="layer-chip">
                <span class="layer-dot" :class="layer" />
                {{ layer }} · {{ count }}
              </div>
            </div>
            <div class="config-table-wrap">
              <table class="config-table">
                <thead>
                  <tr><th>参数</th><th>生效值</th><th>来源层</th></tr>
                </thead>
                <tbody>
                  <tr v-for="row in configRows" :key="row.key">
                    <td><code>{{ row.key }}</code></td>
                    <td><span class="config-value">{{ row.value }}</span></td>
                    <td>
                      <span class="source-tag" :class="row.source">
                        <span class="source-dot" />{{ row.source }}
                      </span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
          <el-empty v-else description="选择租户查看配置" :image-size="80" />
        </div>
      </el-col>
    </el-row>

    <!-- 覆盖链说明 -->
    <div class="kb-card chain-card">
      <div class="panel-header"><el-icon><Connection /></el-icon> 配置覆盖链说明</div>
      <div class="chain-flow">
        <div v-for="(layer, i) in layers" :key="layer.name" class="chain-node">
          <div class="chain-icon" :class="layer.name"><el-icon><component :is="layer.icon" /></el-icon></div>
          <div class="chain-label"><b>{{ layer.name }}</b><span>{{ layer.desc }}</span></div>
          <div v-if="i < layers.length - 1" class="chain-arrow"><el-icon><ArrowRight /></el-icon></div>
        </div>
      </div>
      <div class="chain-note">越靠右优先级越高。每个参数的来源层可在上方表格的「来源层」列查看。</div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  OfficeBuilding, Select, Setting, Refresh, InfoFilled, Connection, ArrowRight,
  Compass, OfficeBuilding as TenantIcon, Document, Files,
} from '@element-plus/icons-vue'
import http, { errorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const tenants = ref<string[]>([])
const selected = ref('')
const sourceType = ref('pdf')
const config = ref<Record<string, unknown> | null>(null)
const error = ref('')

const configRows = computed(() => {
  if (!config.value) return []
  const sources = (config.value.sources ?? {}) as Record<string, string>
  return ['chunk_size', 'chunk_overlap', 'top_k', 'top_n', 'score_threshold'].map((key) => ({
    key,
    value: String(config.value![key]),
    source: sources[key] ?? 'global',
  }))
})

const layerCounts = computed(() => {
  const counts: Record<string, number> = {}
  for (const row of configRows.value) counts[row.source] = (counts[row.source] ?? 0) + 1
  return counts
})

const layers = [
  { name: 'global', desc: '全局默认', icon: Compass },
  { name: 'tenant', desc: '租户级', icon: TenantIcon },
  { name: 'source', desc: '文档类型级', icon: Document },
  { name: 'document', desc: '文档级', icon: Files },
]

async function load() {
  if (!auth.isAdmin) {
    error.value = '需要管理员权限。请在登录页选择「管理员」角色。'
    return
  }
  try {
    const { data } = await http.get('/tenants')
    tenants.value = data.tenants
    if (!selected.value && tenants.value.length) {
      selected.value = tenants.value[0]
      await loadConfig()
    }
  } catch (e) {
    error.value = errorMessage(e)
  }
}

async function select(t: string) { selected.value = t; await loadConfig() }

async function loadConfig() {
  if (!selected.value || !auth.isAdmin) return
  try {
    const { data } = await http.get(`/tenants/${selected.value}/config`, {
      params: { source_type: sourceType.value },
    })
    config.value = data
  } catch (e) {
    error.value = errorMessage(e)
  }
}

watch(sourceType, loadConfig)
onMounted(load)
</script>

<style scoped>
.permission-alert { margin-bottom: 16px; }
.tenant-panel, .config-panel, .chain-card { padding: 0; height: 100%; }
.panel-header {
  display: flex; align-items: center; gap: 8px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--kb-border-light);
  font-size: 14px; font-weight: 650;
}
.panel-header > .el-icon:first-child { color: var(--kb-brand-600); }
.config-header-left { display: flex; align-items: center; gap: 8px; flex: 1; }
.count-badge {
  display: inline-grid; place-items: center; min-width: 20px; height: 20px; padding: 0 6px;
  background: var(--kb-brand-50); color: var(--kb-brand-600);
  border-radius: 999px; font-size: 11px; font-weight: 700;
}
.error-text { padding: 16px 20px; }
.tenant-list { padding: 12px; display: flex; flex-direction: column; gap: 4px; }
.tenant-item {
  display: flex; align-items: center; gap: 10px;
  width: 100%; padding: 10px 12px;
  border: 1px solid transparent;
  border-radius: 10px; background: transparent;
  cursor: pointer; font-size: 13px;
  text-align: left; transition: all var(--kb-transition);
}
.tenant-item:hover { background: var(--kb-surface-soft); }
.tenant-item.active {
  background: var(--kb-brand-50);
  border-color: var(--kb-brand-200);
}
.tenant-avatar {
  width: 30px; height: 30px; flex-shrink: 0;
  border-radius: 8px;
  background: var(--kb-gradient-brand); color: #fff;
  display: grid; place-items: center;
  font-size: 12px; font-weight: 700;
}
.tenant-item.active .tenant-avatar { box-shadow: var(--kb-shadow-glow); }
.tenant-name { flex: 1; font-weight: 500; color: var(--kb-text-regular); }
.tenant-item.active .tenant-name { color: var(--kb-brand-700); font-weight: 650; }
.check { color: var(--kb-brand-600); }
.panel-hint {
  display: flex; align-items: center; gap: 6px;
  margin: 0 12px 12px; padding: 10px 12px;
  background: var(--kb-surface-soft); border-radius: 8px;
  color: var(--kb-text-faint); font-size: 11px;
}

.config-intro { display: flex; gap: 8px; flex-wrap: wrap; padding: 14px 20px 0; }
.layer-chip {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 10px; border-radius: 999px;
  background: var(--kb-surface-soft); font-size: 11px; color: var(--kb-text-muted);
}
.layer-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--kb-text-faint); }
.layer-dot.tenant { background: var(--kb-brand-500); }
.layer-dot.source { background: var(--kb-accent); }
.layer-dot.document { background: var(--kb-success); }
.config-table-wrap { padding: 14px 20px 20px; overflow-x: auto; }
.config-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.config-table th {
  text-align: left; padding: 10px 12px;
  color: var(--kb-text-faint); font-size: 11px; font-weight: 600;
  text-transform: uppercase; letter-spacing: 0.04em;
  border-bottom: 1px solid var(--kb-border);
}
.config-table td { padding: 12px; border-bottom: 1px solid var(--kb-border-light); }
.config-table tr:last-child td { border-bottom: none; }
.config-table code {
  background: var(--kb-surface-soft); padding: 3px 7px;
  border-radius: 5px; font-size: 12px; color: var(--kb-text-regular);
}
.config-value { font-weight: 600; color: var(--kb-text); font-family: 'SF Mono', Consolas, monospace; }
.source-tag {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 4px 10px; border-radius: 999px;
  background: var(--kb-surface-soft); color: var(--kb-text-muted);
  font-size: 11px; font-weight: 600;
}
.source-tag.tenant { background: var(--kb-brand-50); color: var(--kb-brand-700); }
.source-tag.source { background: #faf5ff; color: #7c3aed; }
.source-tag.document { background: #ecfdf5; color: #059669; }
.source-dot { width: 5px; height: 5px; border-radius: 50%; background: currentColor; }

.chain-card { margin-top: 16px; }
.chain-flow { display: flex; align-items: center; gap: 12px; padding: 24px 20px 16px; flex-wrap: wrap; }
.chain-node { display: flex; align-items: center; gap: 10px; }
.chain-icon {
  width: 36px; height: 36px; border-radius: 10px;
  display: grid; place-items: center;
  background: var(--kb-surface-soft); color: var(--kb-text-muted); font-size: 16px;
}
.chain-icon.tenant { background: var(--kb-brand-50); color: var(--kb-brand-600); }
.chain-icon.source { background: #faf5ff; color: #7c3aed; }
.chain-icon.document { background: #ecfdf5; color: #059669; }
.chain-label { display: flex; flex-direction: column; gap: 2px; }
.chain-label b { font-size: 12px; color: var(--kb-text); }
.chain-label span { font-size: 10px; color: var(--kb-text-faint); }
.chain-arrow { color: var(--kb-text-faint); margin: 0 4px; }
.chain-note { padding: 0 20px 20px; color: var(--kb-text-faint); font-size: 11px; }
@media (max-width: 768px) { :deep(.el-col) { margin-bottom: 12px; } }
</style>
