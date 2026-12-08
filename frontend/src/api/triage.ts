/** 批次受理接口：按原输入行送审、核对回执、补办与班次交接清单。 */
import { request } from './client'

export type BatchLine = {
  line_no: number
  text: string
  status: string
  id: number | null
  reason: string | null
  next_step: string | null
  resubmittable: boolean
  deferred: boolean
  owner: string | null
  suggested?: string | null
  score?: number | null
  reviewed?: string | null
  note?: string
}

export type MakeupState = {
  remaining: number
  used_by: string | null
  adopted_feedback_id: number | null
  deferred: { line_no: number; feedback_id: number | null; owner: string | null; next_step: string | null }[]
}

export type BatchReceipt = {
  batch_id: number
  batch_key: string
  created_at: string
  status: string
  total: number
  accepted: number
  rejected: number
  ok: boolean
  replayed: boolean
  results: BatchLine[]
  accepted_predictions: BatchLine[]
  rejected_lines: BatchLine[]
  makeup: MakeupState
  resubmit_results?: BatchLine[]
}

export type HandoverItem = {
  id: number
  batch_id: number
  line_no: number
  feedback_id: number | null
  text: string
  result: string
  next_step: string | null
  resubmittable: boolean
  owner: string | null
  created_at: string
}

async function parse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw new Error(
      typeof body.detail === 'string' ? body.detail : `请求失败（${response.status}）`,
    )
  }
  return (await response.json()) as T
}

export async function submitBatch(batchKey: string, texts: string[]): Promise<BatchReceipt> {
  const response = await request('/api/triage/predict/batch', {
    method: 'POST',
    body: JSON.stringify({ batch_key: batchKey, texts }),
  })
  return parse<BatchReceipt>(response)
}

export async function fetchBatchByKey(batchKey: string): Promise<BatchReceipt | null> {
  const response = await request(`/api/triage/batches/by-key/${encodeURIComponent(batchKey)}`)
  if (response.status === 404) return null
  return parse<BatchReceipt>(response)
}

export async function resubmitBatch(
  batchId: number,
  lines: { line_no: number; text: string }[],
): Promise<BatchReceipt> {
  const response = await request(`/api/triage/batches/${batchId}/resubmit`, {
    method: 'POST',
    body: JSON.stringify({ lines }),
  })
  return parse<BatchReceipt>(response)
}

export async function fetchHandover(batchId: number): Promise<HandoverItem[]> {
  const response = await request(`/api/triage/handover?batch_id=${batchId}`)
  const data = await parse<{ items: HandoverItem[] }>(response)
  return data.items
}
