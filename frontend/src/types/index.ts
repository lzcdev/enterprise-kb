/** 与后端 app/models.py + 管理接口响应一一对应的类型契约。
 * 前后端类型对齐是 TS 的核心价值：后端改字段，这里不改，编译期就报错。
 */

export interface Source {
  doc_id: string
  filename: string
  page: number | null
  title_path: string
  text: string
  score: number
  start_ms?: number | null
  end_ms?: number | null
}

export interface Answer {
  answer: string
  sources: Source[]
  question: string
  elapsed_ms: number
}

export interface DocumentInfo {
  doc_id: string
  tenant_id: string
  filename: string
  source_type: string
  size_bytes: number
  chunk_count: number
  status: 'ready' | 'failed'
  error: string
  created_at: number
  content_hash: string
  namespace: string
}

export interface KnowledgeStats {
  document_count: number
  chunk_count: number
  failed_count: number
  embedding_model: string
  namespace: string
  vectorstore: string
}

export interface EvalReport {
  available: boolean
  metrics: Record<string, number>
  case_count: number
  judge: string
  generated_at: string
}

export interface FeedbackStats {
  total: number
  useful: number
  useful_rate: number
  recent: Array<{
    question: string
    answer: string
    useful: boolean
    trace_id: string
  }>
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  sources?: Source[]
  elapsedMs?: number
  traceId?: string
  streaming?: boolean
  useful?: boolean | null
}
