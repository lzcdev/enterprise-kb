/** Agent API 封装：非流式对话 + 工具清单 + 会话清空。
 *
 * 为什么 Agent 不走 SSE：Agent 一次运行会经历多轮 Thought/Action/Observation，
 * 轨迹是"整段跑完才能完整呈现"的（当然也能流式推事件，但那是下一步）。
 * 首版用普通 POST 返回完整轨迹，简单可靠；真 LLM 档慢的话再加流式。
 */
import http from './client'

export interface AgentStep {
  kind: 'thought' | 'action' | 'observation' | 'final'
  content: string
  tool_name: string
  arguments: Record<string, unknown>
  elapsed_ms: number
}

export interface AgentResult {
  answer: string
  session_id: string | null
  iterations: number
  hit_limit: boolean
  elapsed_ms: number
  steps: AgentStep[]
}

export interface ToolInfo {
  name: string
  description: string
  parameters: Record<string, unknown>
}

export function askAgent(question: string, sessionId?: string | null): Promise<AgentResult> {
  return http.post('/agent/chat', { question, session_id: sessionId ?? null })
    .then((r) => r.data)
}

export function listTools(): Promise<{ tools: ToolInfo[] }> {
  return http.get('/agent/tools').then((r) => r.data)
}

export function clearSession(sessionId: string): Promise<{ ok: boolean }> {
  return http.delete(`/agent/session/${encodeURIComponent(sessionId)}`).then((r) => r.data)
}
