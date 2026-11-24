<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h1 class="page-title">效果看板</h1>
        <p class="page-subtitle">离线 RAGAS 四指标 + 线上用户反馈，构成「测 → 上线 → 盯指标」的闭环</p>
      </div>
      <el-button :icon="Refresh" @click="load">刷新</el-button>
    </div>

    <el-row :gutter="16">
      <!-- 用户反馈环形卡 -->
      <el-col :xs="24" :sm="12" :md="7">
        <div class="kb-card feedback-card" style="height:100%">
          <div class="panel-header">
            <el-icon><Star /></el-icon> 用户反馈
            <span class="header-meta">线上信号</span>
          </div>
          <div class="feedback-body">
            <div class="ring-wrap">
              <el-progress type="circle" :percentage="feedbackPercent" :width="112" :stroke-width="9"
                           :color="rateColor">
                <template #default="{ percentage }">
                  <div class="ring-value">{{ percentage }}<small>%</small></div>
                  <div class="ring-label">有用率</div>
                </template>
              </el-progress>
            </div>
            <div class="feedback-stats">
              <div class="mini-stat">
                <span class="mini-label">总反馈</span>
                <span class="mini-value">{{ feedback?.total ?? '—' }}</span>
              </div>
              <div class="mini-stat">
                <span class="mini-label">有用</span>
                <span class="mini-value success">{{ feedback?.useful ?? '—' }}</span>
              </div>
              <div class="mini-stat">
                <span class="mini-label">没用</span>
                <span class="mini-value danger">{{ (feedback?.total ?? 0) - (feedback?.useful ?? 0) }}</span>
              </div>
            </div>
          </div>
        </div>
      </el-col>

      <!-- RAGAS 四指标 -->
      <el-col :xs="24" :sm="12" :md="17">
        <div class="kb-card metric-card" style="height:100%">
          <div class="panel-header">
            <div class="config-header-left">
              <el-icon><DataAnalysis /></el-icon> RAGAS 四指标
              <el-tag v-if="report?.available" size="small" effect="plain" round>LLM-judge</el-tag>
            </div>
            <span v-if="report?.available" class="header-meta">
              {{ report.case_count }} 题 · {{ report.judge }} · {{ formatDate(report.generated_at) }}
            </span>
          </div>
          <div v-if="report?.available" class="metric-grid">
            <div v-for="(value, key) in report.metrics" :key="key" class="metric-item" :class="{ warn: value < 0.7 }">
              <div class="metric-top">
                <span class="metric-name">{{ METRIC_LABELS[key]?.split('（')[0] || key }}</span>
                <span class="metric-hint">{{ METRIC_LABELS[key]?.match(/（(.+)）/)?.[1] || '' }}</span>
              </div>
              <div class="metric-value">{{ (value * 100).toFixed(0) }}<small>%</small></div>
              <div class="metric-bar">
                <div class="metric-bar-fill" :style="{ width: `${value * 100}%`, background: metricColor(value) }" />
              </div>
              <div class="metric-level" :style="{ color: metricColor(value) }">
                {{ value >= 0.85 ? '优秀' : value >= 0.7 ? '良好' : '待优化' }}
              </div>
            </div>
          </div>
          <div v-else class="metric-empty">
            <el-icon><DataAnalysis /></el-icon>
            <p>尚未生成评测报告</p>
            <code>scripts/run_ragas_eval.py --judge api</code>
          </div>
        </div>
      </el-col>
    </el-row>

    <!-- 最近反馈 -->
    <div class="kb-card feedback-table-card">
      <div class="panel-header">
        <el-icon><ChatLineSquare /></el-icon> 最近反馈
        <span class="header-meta">最多 20 条</span>
      </div>
      <el-table :data="feedback?.recent ?? []" stripe size="small">
        <el-table-column prop="question" label="问题" min-width="180" show-overflow-tooltip />
        <el-table-column prop="answer" label="答案" min-width="240" show-overflow-tooltip />
        <el-table-column label="评价" width="90" align="center">
          <template #default="{ row }">
            <span class="status-badge" :class="row.useful ? 'useful' : 'not-useful'">
              <span class="status-dot" />{{ row.useful ? '有用' : '没用' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="trace_id" label="Trace ID" width="160" show-overflow-tooltip>
          <template #default="{ row }"><span class="mono trace-cell">{{ row.trace_id }}</span></template>
        </el-table-column>
        <template #empty>
          <div class="empty-table">
            <el-icon><ChatLineSquare /></el-icon>
            <p>暂无反馈</p>
            <span class="muted">去问答页点「有用 / 没用」试试</span>
          </div>
        </template>
      </el-table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  Refresh, Star, DataAnalysis, ChatLineSquare,
} from '@element-plus/icons-vue'
import { getEvalReport, getFeedbackStats } from '@/api/resources'
import { errorMessage } from '@/api/client'
import type { EvalReport, FeedbackStats } from '@/types'

const report = ref<EvalReport | null>(null)
const feedback = ref<FeedbackStats | null>(null)
const METRIC_LABELS: Record<string, string> = {
  faithfulness: '忠实度（防编造）',
  answer_relevancy: '答案相关性',
  context_precision: '上下文精度（排序）',
  context_recall: '上下文召回（覆盖）',
}

const feedbackPercent = computed(() => Math.round((feedback.value?.useful_rate ?? 0) * 100))
const rateColor = computed(() => {
  const r = feedback.value?.useful_rate ?? 0
  return r >= 0.8 ? '#10b981' : r >= 0.6 ? '#f59e0b' : '#ef4444'
})

function metricColor(v: number) {
  return v >= 0.85 ? '#10b981' : v >= 0.7 ? '#f59e0b' : '#ef4444'
}
function formatDate(s: string) {
  if (!s) return ''
  return s.replace('T', ' ').slice(0, 16)
}

async function load() {
  try {
    [report.value, feedback.value] = await Promise.all([getEvalReport(), getFeedbackStats()])
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
onMounted(load)
</script>

<style scoped>
.panel-header {
  display: flex; align-items: center; gap: 8px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--kb-border-light);
  font-size: 14px; font-weight: 650;
}
.panel-header > .el-icon:first-child { color: var(--kb-brand-600); }
.config-header-left { display: flex; align-items: center; gap: 8px; flex: 1; }
.header-meta { margin-left: auto; color: var(--kb-text-faint); font-size: 11px; font-weight: 400; }
:deep(.el-col) { margin-bottom: 16px; }

/* 用户反馈环形 */
.feedback-body { display: flex; flex-direction: column; align-items: center; padding: 24px 20px; }
.ring-wrap { margin-bottom: 22px; }
.ring-value { font-size: 26px; font-weight: 700; letter-spacing: -0.03em; color: var(--kb-text); }
.ring-value small { font-size: 14px; color: var(--kb-text-muted); }
.ring-label { font-size: 11px; color: var(--kb-text-faint); margin-top: 2px; }
.feedback-stats { display: flex; width: 100%; gap: 8px; }
.mini-stat {
  flex: 1; display: flex; flex-direction: column; align-items: center; gap: 6px;
  padding: 12px 8px; background: var(--kb-surface-soft); border-radius: 10px;
}
.mini-label { font-size: 11px; color: var(--kb-text-muted); }
.mini-value { font-size: 20px; font-weight: 700; color: var(--kb-text); }
.mini-value.success { color: var(--kb-success); }
.mini-value.danger { color: var(--kb-danger); }

/* 指标网格 */
.metric-grid {
  display: grid; grid-template-columns: repeat(4, 1fr);
  gap: 14px; padding: 20px;
}
.metric-item {
  padding: 16px;
  border: 1px solid var(--kb-border-light);
  border-radius: 12px;
  background: var(--kb-surface);
  transition: all var(--kb-transition);
}
.metric-item:hover { box-shadow: var(--kb-shadow-sm); transform: translateY(-2px); }
.metric-top { display: flex; flex-direction: column; min-height: 34px; }
.metric-name { font-size: 12px; font-weight: 600; color: var(--kb-text-regular); }
.metric-hint { font-size: 10px; color: var(--kb-text-faint); margin-top: 2px; }
.metric-value { font-size: 28px; font-weight: 700; letter-spacing: -0.03em; margin: 10px 0 12px; }
.metric-value small { font-size: 14px; color: var(--kb-text-muted); }
.metric-bar { height: 6px; border-radius: 3px; background: var(--kb-surface-soft); overflow: hidden; }
.metric-bar-fill { height: 100%; border-radius: 3px; transition: width 0.6s var(--kb-ease); }
.metric-level { font-size: 10px; font-weight: 600; text-align: right; margin-top: 6px; }
.metric-empty {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  min-height: 180px; color: var(--kb-text-faint); gap: 8px;
}
.metric-empty .el-icon { font-size: 36px; }
.metric-empty p { margin: 0; font-size: 13px; }
.metric-empty code { font-size: 11px; background: var(--kb-surface-soft); padding: 4px 8px; border-radius: 5px; }

/* 反馈表 */
.feedback-table-card { overflow: hidden; margin-top: 4px; }
.status-badge {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 4px 10px; border-radius: 999px; font-size: 11px; font-weight: 600;
}
.status-badge.useful { background: #ecfdf5; color: #059669; }
.status-badge.not-useful { background: #fef2f2; color: #dc2626; }
.status-dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.trace-cell { font-size: 11px; color: var(--kb-text-faint); }
.empty-table { padding: 36px 20px; text-align: center; color: var(--kb-text-muted); }
.empty-table .el-icon { font-size: 32px; color: var(--kb-text-faint); }
.empty-table p { margin: 8px 0 2px; font-weight: 600; color: var(--kb-text-regular); }

@media (max-width: 1200px) { .metric-grid { grid-template-columns: repeat(2, 1fr); } }
@media (max-width: 560px) { .metric-grid { grid-template-columns: 1fr 1fr; gap: 10px; } }
</style>
