import { Link } from 'react-router'
import type { ApprovalResponse } from './api'
import {
  APPROVAL_STATUS_LABEL,
  businessDetailPath,
  businessTypeLabel,
  canDecide,
  formatApprovalTime,
  formatPayloadSnapshot,
  isAgentRunApproval,
} from './approvalView'

export type ApprovalAction = 'approve' | 'reject' | 'cancel'

const ACTION_LABEL: Record<ApprovalAction, string> = {
  approve: '批准',
  reject: '拒绝',
  cancel: '撤销',
}

const ACTION_PENDING_LABEL: Record<ApprovalAction, string> = {
  approve: '批准中…',
  reject: '拒绝中…',
  cancel: '撤销中…',
}

interface ApprovalDetailProps {
  approval: ApprovalResponse
  activeAction: ApprovalAction | null
  reason: string
  onReasonChange: (value: string) => void
  onDecide: (action: ApprovalAction) => void
  notice: string | null
  error: string | null
}

/**
 * 审批详情：纯展示 + 决策入口。
 * 批准/拒绝只代表「审批决策成功」，Run 的恢复与最终状态由后台异步推进，
 * 因此这里不会把 Run 展示成已完成/已失败。
 */
export function ApprovalDetail({
  approval,
  activeAction,
  reason,
  onReasonChange,
  onDecide,
  notice,
  error,
}: ApprovalDetailProps) {
  const decidable = canDecide(approval.status)
  const busy = activeAction !== null
  const agentApproval = isAgentRunApproval(approval)
  const businessPath = businessDetailPath(approval)

  return (
    <article className="panel approval-detail" data-testid="approval-detail">
      <header className="approval-detail-head">
        <h2>{approval.title}</h2>
        <span className={`approval-status approval-${approval.status}`}>
          {APPROVAL_STATUS_LABEL[approval.status]}
        </span>
      </header>

      <dl className="approval-meta">
        <div><dt>审批类型</dt><dd>{approval.approval_type}</dd></div>
        {/* 只有 Agent Run 审批才展示 Run/attempt/Tool；业务审批这些字段为 null。 */}
        {agentApproval ? (
          <>
            <div><dt>工具名称</dt><dd>{approval.tool_name}</dd></div>
            <div><dt>Run ID</dt><dd className="approval-mono">{approval.run_id ?? '—'}</dd></div>
            <div>
              <dt>执行尝试</dt>
              <dd>{approval.attempt !== null ? `第 ${approval.attempt} 次` : '—'}</dd>
            </div>
            <div><dt>Tool Call ID</dt><dd className="approval-mono">{approval.tool_call_id ?? '—'}</dd></div>
          </>
        ) : (
          <>
            <div>
              <dt>业务类型</dt>
              <dd data-testid="approval-business-type">{businessTypeLabel(approval.business_type)}</dd>
            </div>
            <div>
              <dt>业务 ID</dt>
              <dd className="approval-mono" data-testid="approval-business-id">
                {approval.business_id ?? '—'}
              </dd>
            </div>
          </>
        )}
        <div><dt>申请人</dt><dd className="approval-mono">{approval.requested_by}</dd></div>
        <div><dt>申请时间</dt><dd>{formatApprovalTime(approval.created_at)}</dd></div>
        <div><dt>过期时间</dt><dd>{formatApprovalTime(approval.expires_at)}</dd></div>
        <div><dt>决策人</dt><dd className="approval-mono">{approval.decided_by ?? '—'}</dd></div>
        <div><dt>决策时间</dt><dd>{formatApprovalTime(approval.decided_at)}</dd></div>
      </dl>

      {!agentApproval && (
        <p className="muted" data-testid="approval-business-note">
          该审批单直接关联售后业务单据，不涉及 Agent Run，因此没有 Run 事件时间线。
        </p>
      )}

      {businessPath && (
        <p>
          <Link
            className="button"
            data-testid="approval-business-link"
            to={businessPath}
          >
            查看{businessTypeLabel(approval.business_type)}详情
          </Link>
        </p>
      )}

      <section className="approval-block">
        <h3>说明</h3>
        <p className="prewrap muted">{approval.description || '（无描述）'}</p>
      </section>

      <section className="approval-block">
        <h3>参数快照</h3>
        {/* 纯文本渲染序列化结果：不注入 HTML，也不改动原始数据。 */}
        <pre className="approval-payload" data-testid="approval-payload">
          {formatPayloadSnapshot(approval.payload_snapshot)}
        </pre>
      </section>

      {approval.rejection_reason && (
        <section className="approval-block">
          <h3>拒绝原因</h3>
          <p className="prewrap">{approval.rejection_reason}</p>
        </section>
      )}

      {notice && (
        <p className="notice notice-ok" role="status" data-testid="approval-notice">{notice}</p>
      )}
      {error && (
        <p className="notice notice-error" role="alert" data-testid="approval-action-error">{error}</p>
      )}

      {decidable ? (
        <section className="approval-actions" aria-label="审批操作">
          <label htmlFor="approval-reason">
            拒绝原因（可选，最多 1000 字）
            <textarea
              id="approval-reason"
              data-testid="approval-reason"
              rows={2}
              maxLength={1000}
              value={reason}
              disabled={busy}
              onChange={(event) => onReasonChange(event.target.value)}
            />
          </label>
          <div className="approval-action-buttons">
            <button
              className="primary"
              data-testid="approval-approve"
              disabled={busy}
              onClick={() => onDecide('approve')}
            >
              {activeAction === 'approve' ? ACTION_PENDING_LABEL.approve : ACTION_LABEL.approve}
            </button>
            <button
              data-testid="approval-reject"
              disabled={busy}
              onClick={() => onDecide('reject')}
            >
              {activeAction === 'reject' ? ACTION_PENDING_LABEL.reject : ACTION_LABEL.reject}
            </button>
            <button
              data-testid="approval-cancel"
              disabled={busy}
              onClick={() => onDecide('cancel')}
            >
              {activeAction === 'cancel' ? ACTION_PENDING_LABEL.cancel : ACTION_LABEL.cancel}
            </button>
          </div>
        </section>
      ) : (
        <p className="muted" data-testid="approval-readonly">
          该审批单已结束（{APPROVAL_STATUS_LABEL[approval.status]}），不可再决策。
        </p>
      )}
    </article>
  )
}
