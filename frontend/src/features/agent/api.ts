import type { AuthenticatedRequest } from '../../shared/http'
import type { Citation } from '../knowledge/types'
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
  /** 后端根据真实检索写入的引用；历史 Run 可能没有该字段。 */
  citations?: Citation[]
}

export function sendAgentMessage(api: AuthenticatedRequest, message: string) {
  return api<{ response: string; task_status: string; citations?: Citation[] }>(
    '/agent/chat',
    { method: 'POST', body: { message } },
  )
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
  /** 仅 approval_* 事件有值，其余事件为 null。 */
  approval_id: string | null
  /** 仅 knowledge_search_* 事件有值。 */
  knowledge_search_id?: string | null
  /** 仅 knowledge_search_completed 事件有值。 */
  hit_count?: number | null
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

/** 审批单状态，对应后端 ApprovalStatus。 */
export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'expired' | 'cancelled'

/**
 * 审批单详情，对应后端 ApprovalResponse（列表与决策接口共用）。
 *
 * 后端同时支持两类审批：
 * 1. Agent Run 工具审批：run_id / attempt / tool_call_id 有值；
 * 2. 独立业务审批：三者均为 null，用 business_type + business_id 关联原业务单据。
 * 因此这里必须允许为 null，不能假设每条审批都挂在某个 Run 上。
 */
export interface ApprovalResponse {
  approval_id: string
  run_id: string | null
  attempt: number | null
  tool_call_id: string | null
  tool_name: string
  /** 业务审批关联的业务类型：refund、exchange；工具审批为 null。 */
  business_type: string | null
  /** 业务审批关联的业务单据 ID；工具审批为 null。 */
  business_id: string | null
  status: ApprovalStatus
  approval_type: string
  title: string
  description: string | null
  payload_snapshot: Record<string, unknown>
  requested_by: string
  decided_by: string | null
  decision: string | null
  rejection_reason: string | null
  expires_at: string
  decided_at: string | null
  created_at: string
  updated_at: string
}

export interface ApprovalListFilters {
  page: number
  pageSize: number
  status?: ApprovalStatus | null
  runId?: string | null
}

/** GET /api/v1/agent/approvals：分页 + 可选状态、Run 过滤。 */
export function listApprovals(
  api: AuthenticatedRequest,
  filters: ApprovalListFilters,
  signal?: AbortSignal,
) {
  const params = new URLSearchParams({
    page: String(filters.page),
    page_size: String(filters.pageSize),
  })
  if (filters.status) params.set('status', filters.status)
  if (filters.runId) params.set('run_id', filters.runId)
  return api<ApprovalResponse[]>(`/agent/approvals?${params}`, { signal })
}

/** GET /api/v1/agent/approvals/{approval_id}。 */
export function getApproval(
  api: AuthenticatedRequest,
  approvalId: string,
  signal?: AbortSignal,
) {
  return api<ApprovalResponse>(
    `/agent/approvals/${encodeURIComponent(approvalId)}`,
    { signal },
  )
}

/** POST /api/v1/agent/approvals/{approval_id}/approve，无请求体。 */
export function approveApproval(
  api: AuthenticatedRequest,
  approvalId: string,
  signal?: AbortSignal,
) {
  return api<ApprovalResponse>(
    `/agent/approvals/${encodeURIComponent(approvalId)}/approve`,
    { method: 'POST', signal },
  )
}

/** POST /api/v1/agent/approvals/{approval_id}/reject，reason 可选。 */
export function rejectApproval(
  api: AuthenticatedRequest,
  approvalId: string,
  reason?: string,
  signal?: AbortSignal,
) {
  return api<ApprovalResponse>(
    `/agent/approvals/${encodeURIComponent(approvalId)}/reject`,
    { method: 'POST', body: reason ? { reason } : undefined, signal },
  )
}

/** POST /api/v1/agent/approvals/{approval_id}/cancel，无请求体。 */
export function cancelApproval(
  api: AuthenticatedRequest,
  approvalId: string,
  signal?: AbortSignal,
) {
  return api<ApprovalResponse>(
    `/agent/approvals/${encodeURIComponent(approvalId)}/cancel`,
    { method: 'POST', signal },
  )
}
