/** 对话状态：消息列表、流式生成中标志、停止生成。
 *
 * 为什么用 Pinia 而不是组件内 ref？对话页切换路由再回来，消息不该丢；
 * 而且顶部可能需要显示"正在生成"全局状态。状态提升到 store 是标准做法。
 */
import { defineStore } from 'pinia'
import { ref } from 'vue'
import { askStream } from '@/api/chat'
import { submitFeedback, getFeedbackStats } from '@/api/resources'
import type { ChatMessage, FeedbackStats } from '@/types'

let seq = 0
const nextId = () => `m${Date.now()}_${seq++}`

export const useChatStore = defineStore('chat', () => {
  const messages = ref<ChatMessage[]>([])
  const generating = ref(false)
  const error = ref('')
  const feedbackStats = ref<FeedbackStats | null>(null)
  let abortController: AbortController | null = null

  async function send(question: string) {
    if (generating.value || !question.trim()) return
    error.value = ''
    messages.value.push({ id: nextId(), role: 'user', content: question })
    const answerId = nextId()
    messages.value.push({
      id: answerId, role: 'assistant', content: '', streaming: true, useful: null,
    })
    generating.value = true
    abortController = new AbortController()

    const traceId = `fe-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
    await askStream(question, {
      signal: abortController.signal,
      onDelta: (text) => {
        const msg = messages.value.find((m) => m.id === answerId)
        if (msg) msg.content += text
      },
      onDone: (sources, elapsedMs) => {
        const msg = messages.value.find((m) => m.id === answerId)
        if (msg) {
          msg.sources = sources
          msg.elapsedMs = elapsedMs
          msg.traceId = traceId
          msg.streaming = false
        }
        generating.value = false
      },
      onError: (message) => {
        error.value = message
        const msg = messages.value.find((m) => m.id === answerId)
        if (msg) {
          msg.content = msg.content || `生成失败：${message}`
          msg.streaming = false
        }
        generating.value = false
      },
    })
  }

  function stop() {
    abortController?.abort()
    abortController = null
    generating.value = false
  }

  function clear() {
    messages.value = []
    error.value = ''
  }

  /** 重新生成最后一条回答：删掉上一条 assistant 消息，用同一个问题再问一次。
   * 只在非生成中、且最后一条是 assistant 时有效。 */
  function regenerate() {
    if (generating.value) return
    const last = messages.value[messages.value.length - 1]
    if (!last || last.role !== 'assistant') return
    const userMsg = [...messages.value].slice(0, -1).reverse().find((m) => m.role === 'user')
    if (!userMsg) return
    messages.value = messages.value.slice(0, -1)
    send(userMsg.content)
  }

  async function feedback(messageId: string, useful: boolean) {
    const msg = messages.value.find((m) => m.id === messageId)
    if (!msg || msg.useful !== null) return
    const userMsg = [...messages.value].reverse().find((m) => m.role === 'user')
    try {
      await submitFeedback({
        question: userMsg?.content ?? '',
        answer: msg.content,
        useful,
        sources: msg.sources ?? [],
        trace_id: msg.traceId ?? '',
      })
      msg.useful = useful
    } catch (e) {
      error.value = `反馈提交失败：${String(e)}`
    }
  }

  async function loadFeedbackStats() {
    feedbackStats.value = await getFeedbackStats()
  }

  return {
    messages, generating, error, feedbackStats,
    send, stop, clear, feedback, regenerate, loadFeedbackStats,
  }
})
