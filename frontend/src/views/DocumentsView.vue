<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h1 class="page-title">知识库管理</h1>
        <p class="page-subtitle">上传文档即自动解析、切分、向量化并入索引 · 支持 PDF / DOCX / MD / TXT</p>
      </div>
      <el-button type="primary" :icon="Upload" class="primary-action" @click="dialogVisible = true">
        上传文档
      </el-button>
    </div>

    <!-- 概览卡片：一眼看清知识库规模 -->
    <el-row :gutter="16" class="stat-row">
      <el-col :xs="12" :sm="12" :md="6">
        <div class="stat-card kb-card kb-card-hover" style="--stat-accent: var(--kb-brand-500)">
          <div class="stat-icon"><el-icon><Document /></el-icon></div>
          <div class="stat-label">文档总数</div>
          <div class="stat-value">{{ stats?.document_count ?? '—' }}</div>
        </div>
      </el-col>
      <el-col :xs="12" :sm="12" :md="6">
        <div class="stat-card kb-card kb-card-hover" style="--stat-accent: var(--kb-accent)">
          <div class="stat-icon" style="background:#faf5ff;color:var(--kb-accent)"><el-icon><Files /></el-icon></div>
          <div class="stat-label">Chunk 数</div>
          <div class="stat-value">{{ stats?.chunk_count ?? '—' }}</div>
        </div>
      </el-col>
      <el-col :xs="12" :sm="12" :md="6">
        <div class="stat-card kb-card kb-card-hover" style="--stat-accent: var(--kb-info)">
          <div class="stat-icon" style="background:#f0f9ff;color:var(--kb-info)"><el-icon><Cpu /></el-icon></div>
          <div class="stat-label">Embedding 模型</div>
          <div class="stat-value-sm">{{ stats?.embedding_model ?? '—' }}</div>
        </div>
      </el-col>
      <el-col :xs="12" :sm="12" :md="6">
        <div class="stat-card kb-card kb-card-hover" style="--stat-accent: var(--kb-success)">
          <div class="stat-icon" style="background:#ecfdf5;color:var(--kb-success)"><el-icon><Coin /></el-icon></div>
          <div class="stat-label">向量库</div>
          <div class="stat-value-sm">{{ stats?.vectorstore ?? '—' }}</div>
        </div>
      </el-col>
    </el-row>

    <div class="kb-card table-card">
      <div class="table-toolbar">
        <div class="table-title">
          <el-icon><FolderOpened /></el-icon> 文档列表
          <span class="count-badge">{{ filteredDocuments.length }}</span>
        </div>
        <div class="table-tools">
          <el-input v-model="keyword" placeholder="搜索文件名…" clearable size="small"
                    :prefix-icon="Search" style="width: 200px" />
          <el-select v-model="statusFilter" size="small" style="width: 120px">
            <el-option label="全部状态" value="all" />
            <el-option label="已索引" value="ready" />
            <el-option label="失败" value="failed" />
          </el-select>
        </div>
      </div>

      <el-table :data="filteredDocuments" v-loading="loading" stripe class="doc-table">
        <el-table-column prop="filename" label="文件名" min-width="200">
          <template #default="{ row }">
            <div class="file-name">
              <div class="file-icon" :class="row.source_type">
                <el-icon><Document /></el-icon>
                <span>{{ row.source_type?.toUpperCase() }}</span>
              </div>
              <div class="file-meta">
                <span class="file-title">{{ row.filename }}</span>
                <span class="file-sub mono">{{ formatSize(row.size_bytes) }} · {{ formatTime(row.created_at) }}</span>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="chunk_count" label="Chunk 数" width="110" align="center">
          <template #default="{ row }"><span class="chunk-count">{{ row.chunk_count }}</span></template>
        </el-table-column>
        <el-table-column prop="status" label="状态" width="110" align="center">
          <template #default="{ row }">
            <span class="status-badge" :class="row.status">
              <span class="status-dot" />
              {{ row.status === 'ready' ? '已索引' : '失败' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90" align="center" fixed="right">
          <template #default="{ row }">
            <el-tooltip content="删除文档及其向量" placement="top">
              <el-popconfirm title="确认删除该文档及其向量？" @confirm="remove(row.doc_id)">
                <template #reference>
                  <el-button type="danger" size="small" text :icon="Delete" />
                </template>
              </el-popconfirm>
            </el-tooltip>
          </template>
        </el-table-column>
        <template #empty>
          <div class="empty-table">
            <div class="empty-icon"><el-icon><FolderOpened /></el-icon></div>
            <div class="empty-title">{{ keyword ? '没有匹配的文件' : '知识库还是空的' }}</div>
            <div class="muted">{{ keyword ? '换个关键词试试' : '上传第一份文档，或先去问答页体验预置数据' }}</div>
          </div>
        </template>
      </el-table>
    </div>

    <el-dialog v-model="dialogVisible" title="上传文档" width="520px" :close-on-click-modal="false" class="upload-dialog">
      <el-upload
        class="upload-zone"
        drag multiple :auto-upload="false"
        :file-list="fileList"
        :on-change="handleChange"
        :on-remove="(_f: UploadFile, files: UploadFile[]) => handleRemove(files)"
        accept=".pdf,.docx,.md,.txt"
      >
        <el-icon class="el-icon--upload" size="48"><UploadFilled /></el-icon>
        <div class="upload-text">拖拽文件到此处，或 <em>点击选择</em></div>
        <div class="upload-tip">单个文件不超过 20MB · 同名同内容自动去重</div>
      </el-upload>
      <div v-if="uploading" class="upload-progress">
        <el-progress :percentage="progress" :stroke-width="6" />
      </div>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="uploading" :disabled="!fileList.length" @click="doUpload">
          开始上传并建索引
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, type UploadFile, type UploadUserFile } from 'element-plus'
import {
  Upload, UploadFilled, Document, Files, Cpu, Coin, FolderOpened, Search, Delete,
} from '@element-plus/icons-vue'
import {
  getStats, listDocuments, uploadDocumentAsync, getIngestTask, deleteDocument,
} from '@/api/resources'
import { errorMessage } from '@/api/client'
import type { DocumentInfo, KnowledgeStats } from '@/types'

const documents = ref<DocumentInfo[]>([])
const stats = ref<KnowledgeStats | null>(null)
const loading = ref(false)
const dialogVisible = ref(false)
const uploading = ref(false)
const fileList = ref<UploadUserFile[]>([])
const progress = ref(0)
const keyword = ref('')
const statusFilter = ref('all')

const filteredDocuments = computed(() => documents.value.filter((d) => {
  const matchKeyword = !keyword.value || d.filename.toLowerCase().includes(keyword.value.toLowerCase())
  const matchStatus = statusFilter.value === 'all' || d.status === statusFilter.value
  return matchKeyword && matchStatus
}))

async function load() {
  loading.value = true
  try {
    [documents.value, stats.value] = await Promise.all([listDocuments(), getStats()])
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    loading.value = false
  }
}

function handleChange(_file: UploadFile, files: UploadFile[]) { fileList.value = files }
function handleRemove(files: UploadFile[]) { fileList.value = files }

const TERMINAL = new Set(['done', 'failed'])

/** 轮询单个建库任务：每 600ms 查一次进度，终态返回。超时 3 分钟防死等。 */
async function waitForTask(taskId: string, filename: string): Promise<{ ok: boolean; msg?: string }> {
  const deadline = Date.now() + 180_000
  while (Date.now() < deadline) {
    const task = await getIngestTask(taskId)
    progress.value = task.progress
    if (TERMINAL.has(task.status)) {
      return task.status === 'done'
        ? { ok: true }
        : { ok: false, msg: `${filename} 建索引失败：${task.error}` }
    }
    await new Promise((resolve) => setTimeout(resolve, 600))
  }
  return { ok: false, msg: `${filename} 建库超时，请稍后在列表查看` }
}

async function doUpload() {
  uploading.value = true
  progress.value = 0
  const files = fileList.value.filter((f) => f.raw)
  let ok = 0
  try {
    // 先并行提交所有任务（服务端线程池受 INGEST_MAX_WORKERS 限制，不会打满）
    const submitted: { name: string; taskId: string }[] = []
    for (const item of files) {
      try {
        const { task_id } = await uploadDocumentAsync(item.raw!)
        submitted.push({ name: item.name, taskId: task_id })
      } catch (e) {
        ElMessage.error(`${item.name} 提交失败：${errorMessage(e)}`)
      }
    }
    // 逐个轮询（进度条显示当前这个的百分比；多文件时总进度按完成数折算）
    for (let i = 0; i < submitted.length; i++) {
      const result = await waitForTask(submitted[i].taskId, submitted[i].name)
      if (result.ok) ok += 1
      else if (result.msg) ElMessage.warning(result.msg)
      progress.value = Math.round(((i + 1) / submitted.length) * 100)
    }
  } finally {
    uploading.value = false
  }
  if (ok) {
    ElMessage.success(`成功处理 ${ok} 个文件`)
    dialogVisible.value = false
    fileList.value = []
    await load()
  }
}

async function remove(docId: string) {
  try {
    await deleteDocument(docId)
    ElMessage.success('已删除')
    await load()
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}

function formatSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}
function formatTime(ts: number) {
  return new Date(ts * 1000).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

onMounted(load)
</script>

<style scoped>
.stat-row { margin-bottom: 20px; }
:deep(.el-col) { margin-bottom: 12px; }
.primary-action { box-shadow: var(--kb-shadow-glow); }
.table-card { overflow: hidden; }
.table-toolbar {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; flex-wrap: wrap;
  padding: 16px 20px;
  border-bottom: 1px solid var(--kb-border-light);
}
.table-title { display: flex; align-items: center; gap: 8px; font-size: 15px; font-weight: 650; }
.table-title .el-icon { color: var(--kb-brand-600); }
.count-badge {
  display: inline-grid; place-items: center;
  min-width: 22px; height: 22px; padding: 0 6px;
  background: var(--kb-brand-50); color: var(--kb-brand-600);
  border-radius: 999px; font-size: 11px; font-weight: 700;
}
.table-tools { display: flex; gap: 8px; flex-wrap: wrap; }
.doc-table { --el-table-border-color: var(--kb-border-light); }

.file-name { display: flex; align-items: center; gap: 12px; }
.file-icon {
  width: 38px; height: 38px; flex-shrink: 0;
  border-radius: 9px;
  display: flex; flex-direction: column;
  align-items: center; justify-content: center;
  background: var(--kb-brand-50); color: var(--kb-brand-600);
  gap: 0;
}
.file-icon .el-icon { font-size: 15px; }
.file-icon span { font-size: 7px; font-weight: 700; letter-spacing: 0.02em; }
.file-icon.md { background: #f5f3ff; color: #7c3aed; }
.file-icon.pdf { background: #fef2f2; color: #ef4444; }
.file-icon.docx { background: #eff6ff; color: #3b82f6; }
.file-meta { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.file-title { font-weight: 600; font-size: 13px; color: var(--kb-text); overflow: hidden; text-overflow: ellipsis; }
.file-sub { font-size: 11px; color: var(--kb-text-faint); }
.chunk-count { font-weight: 700; color: var(--kb-brand-600); font-size: 14px; }
.status-badge {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 4px 10px; border-radius: 999px;
  font-size: 11px; font-weight: 600;
}
.status-badge.ready { background: #ecfdf5; color: #059669; }
.status-badge.failed { background: #fef2f2; color: #dc2626; }
.status-dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }

.empty-table { padding: 44px 20px; text-align: center; color: var(--kb-text-muted); }
.empty-icon { font-size: 38px; color: var(--kb-text-faint); margin-bottom: 10px; }
.empty-title { font-weight: 600; color: var(--kb-text-regular); margin-bottom: 4px; }

.upload-zone { text-align: center; }
.upload-text { color: var(--kb-text-regular); font-size: 14px; margin: 8px 0; }
.upload-text em { color: var(--kb-brand-600); font-style: normal; font-weight: 600; }
.upload-tip { color: var(--kb-text-faint); font-size: 12px; margin-top: 6px; }
.upload-progress { margin-top: 16px; }

@media (max-width: 768px) {
  .table-tools { width: 100%; }
  .table-tools :deep(.el-select) { flex: 1; }
}
</style>
