<template>
  <div class="page agent-page">
    <div class="page-header">
      <div>
        <h1 class="page-title">Agent 工作台</h1>
        <p class="page-sub">模型自己决定调用哪些工具 —— 展开轨迹看它每一步在想什么</p>
      </div>
      <div class="head-actions">
        <el-button size="small" @click="loadTools">
          <el-icon><Refresh /></el-icon> 刷新工具
        </el-button>
        <el-button v-if="sessionId" size="small" type="danger" plain @click="resetSession">
          <el-icon><Delete /></el-icon> 新会话
        </el-button>
      </div>
    </div>

    <div class="agent-grid">
      <!-- 左：工具清单（Agent 的能力边界，面试可讲"可解释性"） -->
      <aside class="tools-panel kb-card">
        <div class="panel-title"><el-icon><Cpu /></el-icon> 可用工具</div>
        <p class="panel-hint">模型只认识这里列出的能力，它自己选调哪个</p>
        <div v-if="tools.length === 0" class="tools-empty">加载中…</div>
        <div v-for="tool in tools" :key="tool.name" class="tool-item">
          <div class="tool-head">
            <span class="tool-name mono">{{ tool.name }}</span>
            <el-tag size="small" effect="plain" round>可调用</el-tag>
          </div>
          <p class="tool-desc">{{ tool.description }}</p>
        </div>
        <div class="session-box">
          <div class="session-label">当前会话</div>
          <div class="session-id mono">{{ sessionId || '单轮模式（无记忆）' }}</div>
          <p class="session-note">有会话 ID 时，后续问题会带上之前对话的上下文</p>
        </div>
      </aside>

      <!-- 右：对话 + 轨迹 -->
      <section class="agent-main">
        <div class="conversation kb-card">
          <div class="conv-head">
            <span class="conv-title">对话</span>
            <el-tag v-if="lastResult" size="small" type="success" effect="light" round>
              {{ lastResult.iterations }} 轮 · {{ Math.round(lastResult.elapsed_ms) }}ms
            </el-tag>
            <el-tag v-if="lastResult?.hit_limit" size="small" type="warning" effect="light" round>
              触及轮次上限
            </el-tag>
          </div>

          <div ref="scrollRef" class="conv-scroll">
            <div v-if="!messages.length" class="agent-empty">
              <div class="empty-icon"><el-icon :size="40"><Cpu /></el-icon></div>
              <h2>Agent 与 RAG 有什么不同？</h2>
              <p>普通问答是固定流水线；这里由模型自己决定调什么工具、几步收敛。</p>
              <div class="suggest-grid">
                <button class="suggest" @click="fillAndAsk('忘记密码怎么办？')">
                  <span class="suggest-tag">知识库</span><span>忘记密码怎么办？</span>
                </button>
                <button class="suggest" @click="fillAndAsk('128乘0.8再加30等于多少？')">
                  <span class="suggest-tag suggest-calc">计算</span><span>128 乘 0.8 再加 30</span>
                </button>
                <button class="suggest" @click="fillAndAsk('现在几点了？')">
                  <span class="suggest-tag suggest-time">时间</span><span>现在几点了？</span>
                </button>
              </div>
            </div>

            <div v-for="(msg, idx) in messages" :key="idx" class="msg-block" :class="msg.role">
              <div class="msg-meta">{{ msg.role === 'user' ? '你' : 'Agent' }} · {{ msg.time }}</div>
              <div class="msg-body">{{ msg.content }}</div>
              <div v-if="msg.result" class="trace-toggle">
                <el-button text size="small" @click="toggleTrace(idx)">
                  <el-icon><component :is="expanded[idx] ? ArrowUp : ArrowDown" /></el-icon>
                  {{ expanded[idx] ? '收起推理轨迹' : `查看推理轨迹（${msg.result.steps.length} 步）` }}
                </el-button>
              </div>

              <!-- 轨迹时间线：Thought → Action → Observation → Final -->
              <div v-if="msg.result && expanded[idx]" class="trace-line">
                <div v-for="(step, si) in msg.result.steps" :key="si" class="trace-step" :class="step.kind">
                  <div class="trace-node">
                    <el-icon v-if="step.kind === 'thought'"><Compass /></el-icon>
                    <el-icon v-else-if="step.kind === 'action'"><Promotion /></el-icon>
                    <el-icon v-else-if="step.kind === 'observation'"><Document /></el-icon>
                    <el-icon v-else><CircleCheck /></el-icon>
                  </div>
                  <div class="trace-content">
                    <div class="trace-kind">
                      {{ { thought: '思考', action: '调用工具', observation: '观察结果', final: '最终答案' }[step.kind] }}
                      <span v-if="step.tool_name" class="trace-tool mono">{{ step.tool_name }}</span>
                      <span v-if="step.elapsed_ms" class="trace-ms">{{ Math.round(step.elapsed_ms) }}ms</span>
                    </div>
                    <pre class="trace-text">{{ step.content }}</pre>
                    <pre v-if="step.kind === 'action' && Object.keys(step.arguments).length" class="trace-args">{{ JSON.stringify(step.arguments, null, 2) }}</pre>
                  </div>
                </div>
              </div>
            </div>

            <div v-if="running" class="msg-block assistant running">
              <div class="msg-meta">Agent · 推理中</div>
              <div class="running-dots"><i /><i /><i /></div>
              <p class="running-hint">模型正在决定下一步动作，可能要调多次工具…</p>
            </div>
          </div>

          <div class="agent-input-area">
            <el-input
              v-model="input"
              placeholder="问一个问题，看 Agent 怎么拆解它…"
              :disabled="running"
              @keyup.enter="send"
            >
              <template #append>
                <el-button type="primary" :loading="running" @click="send">
                  <el-icon><Promotion /></el-icon> 发送
                </el-button>
              </template>
            </el-input>
            <div class="input-hint">Enter 发送 ｜ 相同会话 ID 会带上历史对话</div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { nextTick, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  Cpu, Refresh, Delete, Compass, Promotion, Document, CircleCheck, ArrowUp, ArrowDown,
} from '@element-plus/icons-vue'
import { askAgent, clearSession, listTools, type AgentResult, type ToolInfo } from '@/api/agent'
import { errorMessage } from '@/api/client'

interface Message {
  role: 'user' | 'assistant'
  content: string
  time: string
  result?: AgentResult
}

const tools = ref<ToolInfo[]>([])
const messages = ref<Message[]>([])
const input = ref('')
const running = ref(false)
const sessionId = ref<string | null>(null)
const lastResult = ref<AgentResult | null>(null)
const expanded = ref<Record<number, boolean>>({})
const scrollRef = ref<HTMLElement | null>(null)

function now(): string {
  return new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
}

function loadTools() {
  listTools().then((r) => { tools.value = r.tools }).catch((e) => ElMessage.error(errorMessage(e)))
}

function ensureSession() {
  if (!sessionId.value) {
    sessionId.value = `s-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
  }
}

function fillAndAsk(question: string) {
  input.value = question
  send()
}

async function send() {
  const question = input.value.trim()
  if (!question || running.value) return
  ensureSession()
  input.value = ''
  messages.value.push({ role: 'user', content: question, time: now() })
  running.value = true
  await nextTick()
  scrollToBottom()

  try {
    const result = await askAgent(question, sessionId.value)
    lastResult.value = result
    const msgIdx = messages.value.length
    messages.value.push({ role: 'assistant', content: result.answer, time: now(), result })
    expanded.value[msgIdx] = true // 默认展开轨迹——这是 Agent 页最值得看的东西
    if (result.hit_limit) ElMessage.warning('达到最大推理轮次，答案可能不完整')
  } catch (e) {
    ElMessage.error(errorMessage(e))
  } finally {
    running.value = false
    await nextTick()
    scrollToBottom()
  }
}

function toggleTrace(idx: number) {
  expanded.value[idx] = !expanded.value[idx]
}

async function resetSession() {
  if (sessionId.value) {
    try { await clearSession(sessionId.value) } catch { /* 清空失败不影响本地重置 */ }
  }
  sessionId.value = null
  messages.value = []
  lastResult.value = null
  expanded.value = {}
  ElMessage.success('已开启新会话')
}

function scrollToBottom() {
  nextTick(() => { if (scrollRef.value) scrollRef.value.scrollTop = scrollRef.value.scrollHeight })
}

onMounted(loadTools)
</script>

<style scoped>
.agent-page { max-width: 1600px; }
.head-actions { display: flex; gap: 8px; }
.agent-grid {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}
.tools-panel { padding: 20px; position: sticky; top: 20px; }
.panel-title { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 500; }
.panel-hint { font-size: 12px; color: var(--kb-text-muted); margin: 6px 0 16px; line-height: 1.6; }
.tools-empty { color: var(--kb-text-muted); font-size: 12px; }
.tool-item { padding: 12px; border-radius: 10px; background: var(--kb-bg-soft); margin-bottom: 10px; border: 1px solid var(--kb-border); }
.tool-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.tool-name { font-size: 12px; font-weight: 500; color: var(--kb-primary); }
.tool-desc { font-size: 11px; color: var(--kb-text-muted); line-height: 1.6; margin: 8px 0 0; }
.session-box { margin-top: 20px; padding-top: 16px; border-top: 1px dashed var(--kb-border); }
.session-label { font-size: 12px; font-weight: 500; }
.session-id { font-size: 11px; color: var(--kb-primary); margin-top: 6px; word-break: break-all; }
.session-note { font-size: 11px; color: var(--kb-text-muted); margin: 6px 0 0; line-height: 1.5; }

.agent-main { min-width: 0; }
.conversation { display: flex; flex-direction: column; height: calc(100vh - 200px); min-height: 560px; overflow: hidden; }
.conv-head { display: flex; align-items: center; gap: 10px; padding: 14px 20px; border-bottom: 1px solid var(--kb-border); }
.conv-title { font-size: 14px; font-weight: 500; }
.conv-scroll { flex: 1; overflow-y: auto; padding: 20px; }
.agent-empty { text-align: center; padding: 48px 16px; }
.empty-icon { color: var(--kb-primary); margin-bottom: 12px; }
.agent-empty h2 { font-size: 17px; font-weight: 500; margin: 0 0 8px; }
.agent-empty p { color: var(--kb-text-muted); font-size: 13px; margin: 0 auto 24px; max-width: 480px; line-height: 1.7; }
.suggest-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; max-width: 700px; margin: 0 auto; }
.suggest { display: flex; align-items: center; gap: 10px; padding: 12px 14px; background: var(--kb-bg); border: 1px solid var(--kb-border); border-radius: 10px; cursor: pointer; text-align: left; font-size: 13px; color: var(--kb-text); transition: border-color .18s, transform .18s; }
.suggest:hover { border-color: var(--kb-primary); transform: translateY(-2px); }
.suggest-tag { font-size: 10px; padding: 2px 8px; border-radius: 20px; background: var(--kb-primary-light); color: var(--kb-primary); white-space: nowrap; }
.suggest-calc { background: #fef3e2; color: #b45309; }
.suggest-time { background: #e6f7f1; color: #0f6e56; }

.msg-block { margin-bottom: 20px; }
.msg-meta { font-size: 11px; color: var(--kb-text-muted); margin-bottom: 6px; }
.msg-body { padding: 12px 16px; border-radius: 12px; line-height: 1.7; font-size: 13px; white-space: pre-wrap; word-break: break-word; }
.msg-block.user .msg-body { background: var(--kb-primary); color: #fff; margin-left: 15%; border-bottom-right-radius: 4px; }
.msg-block.assistant .msg-body { background: var(--kb-bg-soft); border: 1px solid var(--kb-border); margin-right: 10%; border-bottom-left-radius: 4px; }
.trace-toggle { margin-top: 4px; }

.trace-line { margin-top: 10px; border-left: 2px solid var(--kb-border); padding-left: 14px; }
.trace-step { position: relative; padding: 8px 0 12px; }
.trace-node { position: absolute; left: -23px; top: 10px; width: 20px; height: 20px; border-radius: 50%; background: var(--kb-bg); border: 1px solid var(--kb-border); display: flex; align-items: center; justify-content: center; font-size: 11px; }
.trace-step.thought .trace-node { color: #7c3aed; border-color: #c4b5fd; }
.trace-step.action .trace-node { color: #b45309; border-color: #fcd34d; }
.trace-step.observation .trace-node { color: #0f6e56; border-color: #6ee7b7; }
.trace-step.final .trace-node { color: var(--kb-primary); border-color: var(--kb-primary); }
.trace-kind { font-size: 11px; font-weight: 500; color: var(--kb-text-secondary); margin-bottom: 4px; display: flex; gap: 8px; align-items: center; }
.trace-tool { color: #b45309; }
.trace-ms { color: var(--kb-text-muted); }
.trace-text { font-size: 12px; line-height: 1.6; margin: 0; white-space: pre-wrap; word-break: break-word; color: var(--kb-text-secondary); }
.trace-args { font-size: 11px; background: var(--kb-bg-soft); border-radius: 6px; padding: 8px 10px; margin: 6px 0 0; color: var(--kb-text-muted); }

.running-dots { display: flex; gap: 5px; padding: 14px 16px; }
.running-dots i { width: 7px; height: 7px; border-radius: 50%; background: var(--kb-primary); animation: pulse 1.2s infinite; }
.running-dots i:nth-child(2) { animation-delay: .2s; }
.running-dots i:nth-child(3) { animation-delay: .4s; }
@keyframes pulse { 0%, 60%, 100% { opacity: .25; } 30% { opacity: 1; } }
.running-hint { font-size: 11px; color: var(--kb-text-muted); margin: 0 16px 4px; }

.agent-input-area { padding: 14px 20px 16px; border-top: 1px solid var(--kb-border); }
.input-hint { font-size: 11px; color: var(--kb-text-muted); margin-top: 8px; }

@media (max-width: 900px) {
  .agent-grid { grid-template-columns: 1fr; }
  .tools-panel { position: static; }
  .conversation { height: calc(100vh - 180px); }
  .msg-block.user .msg-body { margin-left: 5%; }
  .msg-block.assistant .msg-body { margin-right: 2%; }
}
</style>
