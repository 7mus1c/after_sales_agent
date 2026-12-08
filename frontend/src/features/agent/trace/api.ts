import type { AuthenticatedRequest } from '../../../shared/http'
import type { RunEventHistoryItem } from '../api'
import type { RunEventStatus } from '../sse/types'

/** 后端 AggregateDuration：多条记录耗时之和，incomplete_count>0 表示不完整。 */
export interface AggregateDuration {
  total_ms: number | null
  item_count: number
  incomplete_count: number
  complete: boolean
}

/** 后端 DurationWindow：complete=false 表示缺少结束事件。 */
export interface DurationWindow {
  started_at: string | null
  finished_at: string | null
  duration_ms: number | null
  complete: boolean
}

/** Token 统计；available=false 表示 Provider 没有返回真实用量。 */
export interface TokenUsage {
  available: boolean
  input_tokens: number | null
  output_tokens: number | null
  total_tokens: number | null
  calls: number
  calls_without_usage: number
}

export interface TraceRunInfo {
  run_id: string
  status: RunEventStatus
  message: string
  attempt: number
  created_at: string
  started_at: string | null
  finished_at: string | null
  ticket_id: string | null
  error: string | null
  result_available: boolean
  citations_count: number
  thread_id: string
}

export interface AttemptSummary {
  attempt: number
  status: RunEventStatus | null
  started_at: string | null
  finished_at: string | null
  error: string | null
  event_count: number
  has_approval_wait: boolean
  recovered: boolean
  retried: boolean
  superseded_by: number | null
  duration: DurationWindow
  tokens: TokenUsage
  step_count: number
  step_duration: AggregateDuration
  model_call_count: number
  model_duration: AggregateDuration
  tool_call_count: number
  tool_duration: AggregateDuration
  knowledge_search_count: number
  knowledge_duration: AggregateDuration
  approval_count: number
}

export interface TraceTotals {
  run_duration: DurationWindow
  tokens: TokenUsage
  steps: number
  step_duration: AggregateDuration
  model_calls: number
  model_duration: AggregateDuration
  tool_calls: number
  tool_duration: AggregateDuration
  knowledge_searches: number
  knowledge_duration: AggregateDuration
  approvals: number
  citations: number
}

export interface TraceOverview {
  run: TraceRunInfo
  attempts: AttemptSummary[]
  totals: TraceTotals
}

export interface RunEventPage {
  items: RunEventHistoryItem[]
  total: number
  page: number
  page_size: number
}

export interface ToolCallDetail {
  tool_id: string | null
  tool_call_id: string | null
  tool_name: string
  status: 'running' | 'succeeded' | 'business_failed' | 'unknown_result' | 'failed'
  business_success: boolean | null
  started_at: string | null
  finished_at: string | null
  duration: DurationWindow
  snapshot_available: boolean
  input_summary: unknown
  output_summary: unknown
  redacted_fields: number
  hidden_fields: number
  truncated: boolean
  error_type: string | null
  error: string | null
  seq_started: number | null
  seq_finished: number | null
}

export interface ToolCallPage {
  items: ToolCallDetail[]
  total: number
  page: number
  page_size: number
}

export interface KnowledgeSearchDetail {
  knowledge_search_id: string
  status: 'running' | 'completed' | 'failed'
  started_at: string | null
  finished_at: string | null
  duration: DurationWindow
  hit_count: number | null
  error: string | null
}

export interface CitationTrace {
  citation_id: string
  accessible: boolean
  attempt: number | null
  document_id: string | null
  document_version_id: string | null
  chunk_id: string | null
  document_title: string | null
  page_number: number | null
  section_title: string | null
  excerpt: string | null
}

export interface KnowledgeTrace {
  searches: KnowledgeSearchDetail[]
  citations: CitationTrace[]
}

export interface RunApprovalDetail {
  approval_id: string
  attempt: number | null
  tool_name: string
  tool_call_id: string | null
  approval_type: string
  title: string
  description: string | null
  status: string
  decision: string | null
  requested_by: string
  decided_by: string | null
  rejection_reason: string | null
  created_at: string
  expires_at: string
  decided_at: string | null
  payload_summary: unknown
  redacted_fields: number
  hidden_fields: number
  truncated: boolean
}

export interface ModelCallDetail {
  call_id: string
  model_name: string | null
  node_name: string | null
  status: 'running' | 'succeeded' | 'failed'
  started_at: string | null
  finished_at: string | null
  duration: DurationWindow
  tokens: TokenUsage
  error_type: string | null
}

export interface ModelCallList {
  items: ModelCallDetail[]
  tokens: TokenUsage
  duration: AggregateDuration
}

export interface CheckpointSummary {
  checkpoint_id: string
  parent_checkpoint_id: string | null
  checkpoint_ns: string
  thread_id: string
  created_at: string | null
  step: number | null
  source: string | null
}

export interface CheckpointPage {
  items: CheckpointSummary[]
  total: number
  page: number
  page_size: number
}

export interface CheckpointDetail extends CheckpointSummary {
  updated_channels: string[]
  channel_names: string[]
  has_messages: boolean
  message_count: number | null
  state: Record<string, unknown>
}

function attemptPath(runId: string, attempt: number, suffix: string) {
  return `/agent/runs/${encodeURIComponent(runId)}/attempts/${attempt}/${suffix}`
}

export function getRunTrace(
  api: AuthenticatedRequest,
  runId: string,
  signal?: AbortSignal,
) {
  return api<TraceOverview>(`/agent/runs/${encodeURIComponent(runId)}/trace`, {
    signal,
  })
}

export function listAttemptEvents(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  page = 1,
  pageSize = 100,
  signal?: AbortSignal,
) {
  return api<RunEventPage>(
    `${attemptPath(runId, attempt, 'events')}?page=${page}&page_size=${pageSize}`,
    { signal },
  )
}

export function listAttemptTools(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  page = 1,
  pageSize = 50,
  signal?: AbortSignal,
) {
  return api<ToolCallPage>(
    `${attemptPath(runId, attempt, 'tools')}?page=${page}&page_size=${pageSize}`,
    { signal },
  )
}

export function getAttemptKnowledge(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  signal?: AbortSignal,
) {
  return api<KnowledgeTrace>(
    attemptPath(runId, attempt, 'knowledge-searches'),
    { signal },
  )
}

export function listAttemptApprovals(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  signal?: AbortSignal,
) {
  return api<RunApprovalDetail[]>(attemptPath(runId, attempt, 'approvals'), {
    signal,
  })
}

export function listAttemptModelCalls(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  signal?: AbortSignal,
) {
  return api<ModelCallList>(attemptPath(runId, attempt, 'model-calls'), {
    signal,
  })
}

export function listAttemptCheckpoints(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  page = 1,
  pageSize = 20,
  signal?: AbortSignal,
) {
  return api<CheckpointPage>(
    `${attemptPath(runId, attempt, 'checkpoints')}?page=${page}&page_size=${pageSize}`,
    { signal },
  )
}

export function getAttemptCheckpoint(
  api: AuthenticatedRequest,
  runId: string,
  attempt: number,
  checkpointId: string,
  signal?: AbortSignal,
) {
  return api<CheckpointDetail>(
    `${attemptPath(runId, attempt, 'checkpoints')}/${encodeURIComponent(checkpointId)}`,
    { signal },
  )
}
