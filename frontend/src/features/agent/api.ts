import type { AuthenticatedRequest } from '../../shared/http'
import type { RunEventStatus, RunEventType } from './sse/types'

/** POST /api/v1/agent/runs 的响应结构，对应后端 AgentRunAccepted。 */
export interface AgentRunAccepted {
  run_id: string
  status: RunEventStatus
}

/** GET /api/v1/agent/runs/{run_id} 的响应结构，对应后端 AgentRunResponse。 */
export interface AgentRunDetail {
  run_id: string
  status: RunEventStatus
  message: string
  attempt: number
  created_at: string
  started_at: string | null
  finished_at: string | null
  ticket_id: string | null
  result: string | null
  error: string | null
}

export function sendAgentMessage(api: AuthenticatedRequest, message: string) {
  return api<{ response: string; task_status: string }>('/agent/chat', { method: 'POST', body: { message } })
}

export function createAgentRun(
  api: AuthenticatedRequest,
  message: string,
  idempotencyKey: string,
  signal?: AbortSignal,
) {
  return api<AgentRunAccepted>('/agent/runs', {
    method: 'POST',
    body: { message },
    headers: { 'Idempotency-Key': idempotencyKey },
    signal,
  })
}

export function getAgentRun(
  api: AuthenticatedRequest,
  runId: string,
  signal?: AbortSignal,
) {
  return api<AgentRunDetail>(
    `/agent/runs/${encodeURIComponent(runId)}`,
    { signal },
  )
}

/** GET /api/v1/agent/runs/{run_id}/events 的条目结构，对应后端 RunEventResponse（无 run_id 字段）。 */
export interface RunEventHistoryItem {
  seq: number
  event_type: RunEventType
  status: RunEventStatus | null
  attempt: number
  error: string | null
  step_id: string | null
  step_name: string | null
  tool_id: string | null
  tool_name: string | null
  success: boolean | null
  error_type: string | null
  created_at: string
}

/** 加载 Run 的全部历史事件（after_seq=0，后端按 seq 升序返回）。 */
export function listRunEvents(
  api: AuthenticatedRequest,
  runId: string,
  signal?: AbortSignal,
) {
  return api<RunEventHistoryItem[]>(
    `/agent/runs/${encodeURIComponent(runId)}/events?after_seq=0`,
    { signal },
  )
}

/** POST /agent/runs/{run_id}/retry，body 为后端 AgentRunRetryRequest。 */
export function retryAgentRun(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  signal?: AbortSignal,
) {
  return api<AgentRunAccepted>(
    `/agent/runs/${encodeURIComponent(runId)}/retry`,
    { method: 'POST', body: { attempt }, signal },
  )
}

/** POST /agent/runs/{run_id}/cancel，返回取消后的 Run 详情。 */
export function cancelAgentRun(
  api: AuthenticatedRequest,
  runId: string,
  signal?: AbortSignal,
) {
  return api<AgentRunDetail>(
    `/agent/runs/${encodeURIComponent(runId)}/cancel`,
    { method: 'POST', signal },
  )
}
