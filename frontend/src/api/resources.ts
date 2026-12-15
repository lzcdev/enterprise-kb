/** 文档管理 / 反馈 / 评测看板的 API 封装。 */
import http from './client'
import type {
  DocumentInfo, KnowledgeStats, EvalReport, FeedbackStats,
} from '@/types'

export async function getStats(): Promise<KnowledgeStats> {
  const { data } = await http.get('/documents/stats')
  return data
}

export async function listDocuments(): Promise<DocumentInfo[]> {
  const { data } = await http.get('/documents')
  return data.documents
}

export async function uploadDocument(
  file: File,
  onProgress?: (percent: number) => void,
): Promise<DocumentInfo> {
  const form = new FormData()
  form.append('file', file)
  const { data } = await http.post('/documents/upload', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    // axios 的 onUploadProgress 基于 XHR，能拿到真实上传百分比
    onUploadProgress: (e) => {
      if (e.total && onProgress) onProgress(Math.round((e.loaded / e.total) * 100))
    },
  })
  return data
}

/** 异步建库任务状态（W1）：pending/parsing/chunking/embedding/done/failed。 */
export interface IngestTask {
  task_id: string
  tenant_id: string
  filename: string
  status: string
  progress: number
  doc_id: string
  chunk_count: number
  error: string
  created_at: number
  updated_at: number
}

/** 异步上传：立即返回 task_id，随后轮询 getIngestTask 拿进度。 */
export async function uploadDocumentAsync(file: File): Promise<{ task_id: string; status: string }> {
  const form = new FormData()
  form.append('file', file)
  const { data } = await http.post('/documents/upload/async', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

export async function getIngestTask(taskId: string): Promise<IngestTask> {
  const { data } = await http.get(`/documents/tasks/${taskId}`)
  return data
}

export async function deleteDocument(docId: string): Promise<void> {
  await http.delete(`/documents/${docId}`)
}

export async function submitFeedback(payload: {
  question: string
  answer: string
  useful: boolean
  sources: unknown[]
  trace_id: string
}): Promise<void> {
  await http.post('/feedback', payload)
}

export async function getFeedbackStats(): Promise<FeedbackStats> {
  const { data } = await http.get('/feedback/stats')
  return data
}

export async function getEvalReport(): Promise<EvalReport> {
  const { data } = await http.get('/eval/report')
  return data
}
