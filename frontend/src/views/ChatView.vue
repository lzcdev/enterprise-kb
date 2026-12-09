<template>
  <div class="chat-page">
    <div class="chat-toolbar">
      <div class="toolbar-info">
        <div class="toolbar-title">
          <span class="toolbar-dot" />
          智能问答
          <el-tag size="small" effect="plain" round class="toolbar-tenant">{{ auth.tenantId }}</el-tag>
        </div>
        <div class="page-subtitle">基于知识库回答，每条答案可展开查看引用的原文片段</div>
      </div>
      <el-tooltip content="清空当前对话" placement="bottom">
        <el-button text circle :icon="Delete" :disabled="!chat.messages.length" @click="chat.clear()" />
      </el-tooltip>
    </div>

    <div class="chat-scroll" ref="scrollEl">
      <div class="chat-container">
        <!-- 空状态：品牌化欢迎 + 快捷问题 -->
        <div v-if="chat.messages.length === 0" class="empty-state">
          <div class="welcome-mark"><el-icon><ChatDotRound /></el-icon></div>
          <h2>有什么可以帮您？</h2>
          <p>我会基于当前知识库检索资料，逐步生成答案，并附上引用来源。</p>
          <div class="suggestion-label">试试这些问题</div>
          <div class="suggestions">
            <button v-for="q in suggestions" :key="q" class="suggestion-chip" @click="chat.send(q)">
              <el-icon><Search /></el-icon>{{ q }}
            </button>
          </div>
        </div>

        <template v-for="(m, idx) in chat.messages" :key="m.id">
          <div class="chat-row" :class="m.role">
            <el-avatar :size="34" class="msg-avatar" :class="m.role">
              <el-icon v-if="m.role === 'user'"><User /></el-icon>
              <span v-else class="ai-mark">AI</span>
            </el-avatar>
            <div class="message-block">
              <div class="bubble" :class="m.role">
                <span :class="{ cursor: m.streaming }">{{ m.content }}</span>
                <span v-if="!m.content && m.streaming" class="thinking">思考中…</span>
              </div>

              <!-- 引用溯源卡片 -->
              <div v-if="m.role === 'assistant' && m.sources?.length" class="source-card">
                <div class="source-card-inner">
                  <div class="source-header">
                    <div class="source-header-left">
                      <el-icon><Document /></el-icon>
                      引用了 {{ m.sources.length }} 条资料
                    </div>
                    <el-button text size="small" @click="sourceExpanded[idx] = !sourceExpanded[idx]">
                      {{ sourceExpanded[idx] ? '收起' : '展开' }}
                      <el-icon><component :is="sourceExpanded[idx] ? ArrowUp : ArrowDown" /></el-icon>
                    </el-button>
                  </div>
                  <el-collapse-transition>
                    <div v-show="sourceExpanded[idx]" class="source-list">
                      <div v-for="(s, i) in m.sources" :key="i" class="source-item">
                        <div class="source-head">
                          <span class="source-index">{{ i + 1 }}</span>
                          <span class="source-filename">{{ s.filename }}</span>
                          <el-tag v-if="s.page && s.page > 0" size="small" effect="plain">第 {{ s.page }} 页</el-tag>
                          <span class="source-score">相关度 {{ s.score.toFixed(3) }}</span>
                        </div>
                        <div v-if="s.title_path" class="source-path">{{ s.title_path }}</div>
                        <div class="source-text">{{ s.text }}</div>
                      </div>
                    </div>
                  </el-collapse-transition>
                </div>
              </div>

              <!-- 消息元信息 + 操作栏 -->
              <div v-if="m.role === 'assistant' && !m.streaming && m.content" class="message-actions">
                <span class="msg-meta">
                  <el-icon><Timer /></el-icon> {{ Math.round(m.elapsedMs ?? 0) }}ms
                  <span class="meta-sep">·</span>
                  <span class="mono trace-hint" :title="m.traceId">trace {{ m.traceId?.slice(-8) }}</span>
                </span>
                <div class="action-buttons">
                  <el-tooltip content="复制答案" placement="top">
                    <el-button text circle size="small" :icon="CopyDocument" @click="copyAnswer(m.content)" />
                  </el-tooltip>
                  <el-tooltip content="重新生成" placement="top">
                    <el-button text circle size="small" :icon="Refresh" :disabled="chat.generating" @click="chat.regenerate()" />
                  </el-tooltip>
                  <el-divider direction="vertical" />
                  <el-button
                    size="small" round :type="m.useful === true ? 'success' : 'default'"
                    :plain="m.useful !== true" @click="chat.feedback(m.id, true)"
                  >
                    <el-icon><CircleCheck /></el-icon> 有用
                  </el-button>
                  <el-button
                    size="small" round :type="m.useful === false ? 'danger' : 'default'"
                    :plain="m.useful !== false" @click="chat.feedback(m.id, false)"
                  >
                    <el-icon><CircleClose /></el-icon> 没用
                  </el-button>
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>

    <div class="chat-input-area">
      <div class="input-container">
        <el-alert v-if="chat.error" type="error" :closable="false" :title="chat.error" show-icon class="input-error" />
        <div class="input-box" :class="{ focused: inputFocused }">
          <el-input
            v-model="question"
            :disabled="chat.generating"
            placeholder="输入你的问题，Enter 发送，Shift + Enter 换行"
            type="textarea"
            :autosize="{ minRows: 1, maxRows: 5 }"
            :maxlength="1000"
            resize="none"
            @focus="inputFocused = true"
            @blur="inputFocused = false"
            @keydown="handleKeydown"
          />
          <div class="input-actions">
            <span class="input-hint">
              <el-icon><InfoFilled /></el-icon> 答案由 AI 基于知识库生成，请核对引用原文
            </span>
            <el-button
              v-if="chat.generating" type="danger" size="small" round
              :icon="VideoPause" @click="chat.stop()"
            >停止生成</el-button>
            <el-button
              v-else type="primary" size="small" round
              :disabled="!question.trim()" @click="send"
            >
              发送 <el-icon><Promotion /></el-icon>
            </el-button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { nextTick, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  ChatDotRound, Search, User, Document, Timer, CopyDocument, Refresh,
  CircleCheck, CircleClose, Delete, Promotion, InfoFilled, VideoPause,
  ArrowUp, ArrowDown,
} from '@element-plus/icons-vue'
import { useAuthStore } from '@/stores/auth'
import { useChatStore } from '@/stores/chat'

const auth = useAuthStore()
const chat = useChatStore()
const question = ref('')
const inputFocused = ref(false)
const sourceExpanded = reactive<Record<number, boolean>>({})
const scrollEl = ref<HTMLElement>()
const suggestions = [
  '七天无理由退款的条件是什么？',
  '商品有质量问题多久内可以换货？',
  '忘记密码如何重置？',
]

function send() {
  const q = question.value.trim()
  if (!q) return
  chat.send(q)
  question.value = ''
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    send()
  }
}

async function copyAnswer(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制到剪贴板')
  } catch {
    ElMessage.warning('复制失败，请手动选择文本')
  }
}

// 流式输出时自动滚到底部，但只在用户已接近底部时才滚——
// 否则用户往上翻历史时会被不断拽回底部。
watch(() => chat.messages.map((m) => m.content).join(''), async () => {
  const el = scrollEl.value
  if (!el) return
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 160
  if (nearBottom) {
    await nextTick()
    el.scrollTop = el.scrollHeight
  }
})
</script>

<style scoped>
.chat-page { height: 100%; display: flex; flex-direction: column; overflow: hidden; }

.chat-toolbar {
  display: flex; justify-content: space-between; align-items: center;
  padding: 14px 28px;
  background: var(--kb-surface);
  border-bottom: 1px solid var(--kb-border-light);
  flex-shrink: 0;
}
.toolbar-title { display: flex; align-items: center; gap: 8px; font-size: 15px; font-weight: 650; }
.toolbar-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--kb-brand-500); box-shadow: 0 0 0 3px var(--kb-brand-100); }
.toolbar-tenant { margin-left: 4px; }
.toolbar-info .page-subtitle { margin-top: 2px; font-size: 12px; }

.chat-scroll { background: var(--kb-bg); }
.chat-container { max-width: 960px; margin: 0 auto; }

/* ---- 空状态 ---- */
.empty-state { text-align: center; padding: 9vh 20px 40px; animation: page-in 0.4s var(--kb-ease); }
.welcome-mark {
  width: 64px; height: 64px; margin: 0 auto 20px;
  border-radius: 20px;
  background: var(--kb-gradient-brand);
  display: grid; place-items: center;
  color: #fff; font-size: 30px;
  box-shadow: var(--kb-shadow-glow);
}
.empty-state h2 { font-size: 22px; font-weight: 700; margin: 0 0 8px; letter-spacing: -0.02em; }
.empty-state p {
  color: var(--kb-text-muted); font-size: 14px;
  margin: 0 auto; width: 100%; max-width: min(420px, 100%);
  padding: 0 12px; line-height: 1.7;
  box-sizing: border-box;
}
.suggestion-label { margin: 32px 0 14px; font-size: 12px; color: var(--kb-text-faint); font-weight: 500; }
.suggestions { display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; }
.suggestion-chip {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 10px 16px;
  background: var(--kb-surface);
  border: 1px solid var(--kb-border);
  border-radius: 999px;
  color: var(--kb-text-regular);
  font-size: 13px;
  cursor: pointer;
  box-shadow: var(--kb-shadow-xs);
  transition: all var(--kb-transition);
}
.suggestion-chip:hover {
  border-color: var(--kb-brand-500);
  color: var(--kb-brand-600);
  transform: translateY(-2px);
  box-shadow: var(--kb-shadow-md);
}
.suggestion-chip .el-icon { color: var(--kb-brand-500); }

/* ---- 消息 ---- */
.msg-avatar { flex-shrink: 0; font-size: 14px; font-weight: 700; }
.msg-avatar.user { background: var(--kb-gradient-brand); color: #fff; }
.msg-avatar.assistant { background: #f1f5f9; color: var(--kb-brand-600); border: 1px solid var(--kb-border); }
.ai-mark { font-size: 11px; letter-spacing: -0.02em; }
.message-block { min-width: 0; max-width: min(760px, 78%); display: flex; flex-direction: column; align-items: flex-start; }
.chat-row.user .message-block { align-items: flex-end; }
.thinking { color: var(--kb-text-faint); font-style: italic; }

.source-card { width: 100%; margin-top: 8px; }
.source-card-inner {
  background: var(--kb-surface);
  border: 1px solid var(--kb-border-light);
  border-left: 3px solid var(--kb-brand-500);
  border-radius: var(--kb-radius);
  overflow: hidden;
  box-shadow: var(--kb-shadow-xs);
}
.source-header {
  display: flex; align-items: center; justify-content: space-between;
  padding: 8px 12px 8px 14px;
  font-size: 12px;
  color: var(--kb-text-regular);
}
.source-header-left { display: flex; align-items: center; gap: 6px; font-weight: 600; }
.source-header-left .el-icon { color: var(--kb-brand-500); }
.source-list { padding: 0 14px 12px; }
.source-item { padding: 12px 0; border-top: 1px dashed var(--kb-border); }
.source-item:first-child { border-top: none; }
.source-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.source-index {
  display: inline-grid; place-items: center;
  width: 20px; height: 20px; border-radius: 6px;
  background: var(--kb-brand-50); color: var(--kb-brand-600);
  font-size: 11px; font-weight: 700; flex-shrink: 0;
}
.source-filename { font-weight: 600; font-size: 13px; color: var(--kb-text); }
.source-score { font-size: 11px; color: var(--kb-text-faint); margin-left: auto; }
.source-path { color: var(--kb-brand-600); font-size: 11px; margin: 6px 0 0 28px; }
.source-text {
  font-size: 12px; color: var(--kb-text-muted);
  line-height: 1.7; white-space: pre-wrap;
  margin: 6px 0 0 28px;
  max-height: 120px; overflow-y: auto;
}

.message-actions {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; margin-top: 8px; flex-wrap: wrap;
  width: 100%;
}
.msg-meta { display: flex; align-items: center; gap: 5px; font-size: 11px; color: var(--kb-text-faint); }
.meta-sep { margin: 0 2px; }
.trace-hint { cursor: help; }
.action-buttons { display: flex; align-items: center; gap: 4px; }

/* ---- 输入区 ---- */
.chat-input-area {
  background: var(--kb-surface);
  border-top: 1px solid var(--kb-border-light);
  padding: 16px 28px 20px;
  flex-shrink: 0;
}
.input-container { max-width: 960px; margin: 0 auto; }
.input-error { margin-bottom: 12px; }
.input-box {
  border: 1px solid var(--kb-border);
  border-radius: var(--kb-radius-lg);
  background: var(--kb-bg);
  padding: 12px 14px 10px;
  transition: all var(--kb-transition);
}
.input-box.focused {
  border-color: var(--kb-brand-500);
  background: var(--kb-surface);
  box-shadow: 0 0 0 3px var(--kb-brand-50);
}
.input-box :deep(.el-textarea__inner) {
  background: transparent;
  box-shadow: none !important;
  padding: 0;
  font-size: 14px;
}
.input-actions {
  display: flex; align-items: center; justify-content: space-between;
  margin-top: 8px; gap: 12px;
}
.input-hint { display: flex; align-items: center; gap: 5px; font-size: 11px; color: var(--kb-text-faint); }

@media (max-width: 768px) {
  .chat-toolbar { padding: 12px 16px; }
  .chat-input-area { padding: 12px 14px 14px; }
  .message-block { max-width: 86%; }
  .input-hint { display: none; }
  .message-actions { gap: 6px; }
  .msg-meta { font-size: 10px; }
  /* 窄屏：发送按钮不再被挤到下一行左侧 */
  .input-actions { justify-content: flex-end; }
  .suggestions { flex-direction: column; align-items: stretch; max-width: 320px; margin: 0 auto; }
  .suggestion-chip { justify-content: flex-start; }
}
</style>
