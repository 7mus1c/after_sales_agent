import type { AuthenticatedRequest } from '../../shared/http'
import type {
  Complaint,
  ComplaintAction,
  ComplaintCreateInput,
  ComplaintLevel,
} from './types'

/** POST /api/v1/complaints。 */
export function createComplaint(
  api: AuthenticatedRequest,
  data: ComplaintCreateInput,
  signal: AbortSignal,
) {
  return api<Complaint>('/complaints', { method: 'POST', body: data, signal })
}

/** GET /api/v1/complaints：后端返回数组，没有 total 字段。 */
export function listComplaints(
  api: AuthenticatedRequest,
  filters: { page: number; pageSize: number },
  signal: AbortSignal,
) {
  const params = new URLSearchParams({
    page: String(filters.page),
    page_size: String(filters.pageSize),
  })
  return api<Complaint[]>(`/complaints?${params}`, { signal })
}

/** GET /api/v1/complaints/{complaint_id}。 */
export function getComplaint(
  api: AuthenticatedRequest,
  complaintId: string,
  signal: AbortSignal,
) {
  return api<Complaint>(`/complaints/${encodeURIComponent(complaintId)}`, { signal })
}

/** GET /api/v1/complaints/{complaint_id}/actions：只追加的审计记录。 */
export function listComplaintActions(
  api: AuthenticatedRequest,
  complaintId: string,
  signal: AbortSignal,
) {
  return api<ComplaintAction[]>(
    `/complaints/${encodeURIComponent(complaintId)}/actions`,
    { signal },
  )
}

/** POST /api/v1/complaints/{complaint_id}/escalate。 */
export function escalateComplaint(
  api: AuthenticatedRequest,
  complaintId: string,
  data: { reason: string; new_level: ComplaintLevel },
  signal: AbortSignal,
) {
  return api<Complaint>(
    `/complaints/${encodeURIComponent(complaintId)}/escalate`,
    { method: 'POST', body: data, signal },
  )
}
