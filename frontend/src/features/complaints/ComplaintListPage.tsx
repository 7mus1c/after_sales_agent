import { useCallback } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { listComplaints } from './api'
import {
  complaintLevelTone,
  complaintLevels,
  complaintStatusTone,
  complaintStatuses,
} from './types'
import { StatusChip } from '../afterSales/StatusChip'
import '../afterSales/afterSales.css'

const PAGE_SIZE = 20

export function ComplaintListPage() {
  const { api } = useSession()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedPage = Number(searchParams.get('page'))
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1

  const load = useCallback(
    (signal: AbortSignal) => listComplaints(api, { page, pageSize: PAGE_SIZE }, signal),
    [api, page],
  )
  const { data, error, reload } = useApiData(load)

  function setPage(nextPage: number) {
    const next = new URLSearchParams(searchParams)
    if (nextPage === 1) next.delete('page')
    else next.set('page', String(nextPage))
    setSearchParams(next)
  }

  return (
    <>
      <header className="page-heading">
        <div>
          <h1>投诉管理</h1>
          <p className="muted">查看投诉等级、处理状态与升级操作记录。</p>
        </div>
        <div className="inline-links">
          <button className="refresh" onClick={reload}>刷新</button>
          <Link className="button primary" to="/complaints/new">＋ 新建投诉</Link>
        </div>
      </header>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !data ? (
        <p className="panel empty muted" role="status">正在加载投诉…</p>
      ) : (
        <section className="panel" aria-label="投诉列表" data-testid="complaint-list">
          {data.length > 0 ? (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th scope="col">投诉标题</th>
                    <th scope="col">等级</th>
                    <th scope="col">状态</th>
                    <th scope="col">关联单据</th>
                    <th scope="col">创建时间</th>
                  </tr>
                </thead>
                <tbody>
                  {data.map((complaint) => (
                    <tr key={complaint.id} data-testid={`complaint-row-${complaint.id}`}>
                      <td>
                        <Link className="ticket-link" to={`/complaints/${complaint.id}`}>
                          {complaint.title}
                        </Link>
                      </td>
                      <td>
                        <StatusChip
                          label={complaintLevels[complaint.level] ?? complaint.level}
                          tone={complaintLevelTone[complaint.level] ?? 'neutral'}
                        />
                      </td>
                      <td>
                        <StatusChip
                          label={complaintStatuses[complaint.status] ?? complaint.status}
                          tone={complaintStatusTone[complaint.status] ?? 'neutral'}
                        />
                      </td>
                      <td>
                        {complaint.order_id ? (
                          <Link to={`/orders/${complaint.order_id}`}>订单</Link>
                        ) : complaint.ticket_id ? (
                          <Link to={`/tickets/${complaint.ticket_id}`}>工单</Link>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                      <td className="muted">{formatDateTime(complaint.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="empty muted" data-testid="complaint-empty">暂无投诉。</p>
          )}
          <footer className="pagination">
            <span>每页 {PAGE_SIZE} 条</span>
            <div>
              <button disabled={page <= 1} onClick={() => setPage(page - 1)} data-testid="complaint-prev">
                上一页
              </button>
              <span>第 {page} 页</span>
              <button
                disabled={data.length < PAGE_SIZE}
                onClick={() => setPage(page + 1)}
                data-testid="complaint-next"
              >
                下一页
              </button>
            </div>
          </footer>
        </section>
      )}
    </>
  )
}
