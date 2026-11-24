/** 问答 API：普通 /ask 与流式 /ask/stream。
 *
 * 流式为什么不能用 axios？axios 会把响应体等完整才给，做不到"打字机"效果。
 * 必须用原生 fetch + ReadableStream 读 chunks，自己按 SSE 的 `data: ...\n\n` 切帧。
 * 这是本前端最核心的技术点，面试可以讲清 SSE 帧解析与粘包处理。
 */
import http from './client'
import { useAuthStore } from '@/stores/auth'
import type { Answer, Source } from '@/types'

export async function ask(question: string, topK?: number): Promise<Answer> {
  const { data } = await http.post('/ask', { question, top_k: topK })
  return data
}

export interface StreamHandlers {
  onDelta: (text: string) => void
  onDone: (sources: Source[], elapsedMs: number) => void
  onError: (message: string) => void
  signal?: AbortSignal
}

/** 消费 SSE 流。后端协议见 app/api/main.py::ask_stream 的 docstring。 */
export async function askStream(question: string, handlers: StreamHandlers): Promise<void> {
  const auth = useAuthStore()
  const base = import.meta.env.VITE_API_BASE || '/api'

  let response: Response
  try {
    response = await fetch(`${base}/ask/stream`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${auth.token ?? ''}`,
      },
      body: JSON.stringify({ question }),
      signal: handlers.signal,
    })
  } catch (err) {
    handlers.onError(`网络错误：${String(err)}`)
    return
  }

  if (!response.ok) {
    handlers.onError(`请求失败：HTTP ${response.status}`)
    return
  }
  if (!response.body) {
    handlers.onError('服务端未返回可读流')
    return
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = '' // 跨 chunk 的残留：TCP 不保证一帧正好落在一个 chunk 里

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // 按空行切帧（SSE 规范：事件之间用 \n\n 分隔）
      const frames = buffer.split('\n\n')
      buffer = frames.pop() ?? ''
      for (const frame of frames) {
        const line = frame.split('\n').find((l) => l.startsWith('data: '))
        if (!line) continue
        const payload = line.slice(6).trim()
        if (payload === '[DONE]') continue
        try {
          const evt = JSON.parse(payload)
          if (evt.delta !== undefined) {
            handlers.onDelta(evt.delta)
          } else if (evt.event === 'done') {
            handlers.onDone(evt.sources ?? [], evt.elapsed_ms ?? 0)
          } else if (evt.event === 'error') {
            handlers.onError(evt.message ?? '生成失败')
          }
        } catch {
          // 忽略无法解析的帧，不让一帧坏数据中断整个流
        }
      }
    }
  } catch (err) {
    if ((err as Error).name !== 'AbortError') {
      handlers.onError(`读取流失败：${String(err)}`)
    }
  } finally {
    reader.releaseLock()
  }
}
