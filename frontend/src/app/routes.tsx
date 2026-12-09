import { Link, Navigate, useLocation, useRoutes } from 'react-router'
import type { RouteObject } from 'react-router'
import { AgentChatProvider } from '../features/agent/AgentChatProvider'
import { AgentPage } from '../features/agent/AgentPage'
import { ApprovalPage } from '../features/agent/ApprovalPage'
import { TraceConsolePage } from '../features/agent/trace/TraceConsolePage'
import { AuditLogPage } from '../features/audit/AuditLogPage'
import { LoginPage } from '../features/auth/LoginPage'
import { RequireSession } from '../features/auth/RequireSession'
import { ComplaintDetailPage } from '../features/complaints/ComplaintDetailPage'
import { ComplaintListPage } from '../features/complaints/ComplaintListPage'
import { NewComplaintPage } from '../features/complaints/NewComplaintPage'
import { ExchangeDetailPage } from '../features/exchanges/ExchangeDetailPage'
import { ExchangeHubPage } from '../features/exchanges/ExchangeHubPage'
import { NewExchangePage } from '../features/exchanges/NewExchangePage'
import { KnowledgeDetailPage } from '../features/knowledge/KnowledgeDetailPage'
import { KnowledgeListPage } from '../features/knowledge/KnowledgeListPage'
import { KnowledgeUploadPage } from '../features/knowledge/KnowledgeUploadPage'
import { OrderDetailPage } from '../features/orders/OrderDetailPage'
import { OrderListPage } from '../features/orders/OrderListPage'
import { NewRefundPage } from '../features/refunds/NewRefundPage'
import { RefundDetailPage } from '../features/refunds/RefundDetailPage'
import { RefundListPage } from '../features/refunds/RefundListPage'
import { NewTicketPage } from '../features/tickets/NewTicketPage'
import { TicketDetailPage } from '../features/tickets/TicketDetailPage'
import { TicketListPage } from '../features/tickets/TicketListPage'
import { WorkspaceLayout } from '../layouts/WorkspaceLayout'

const legacyRoute = /^#(\/(?:agent|tickets(?:\/(?:new|[0-9a-f-]{36}))?))$/i

function HomeRedirect() {
  const { hash } = useLocation()
  return <Navigate to={legacyRoute.exec(hash)?.[1] ?? '/tickets'} replace />
}

function NotFoundPage() {
  return <section className="panel empty">
    <h1>页面不存在</h1>
    <Link to="/tickets">返回工单列表</Link>
  </section>
}

const routes: RouteObject[] = [
  { index: true, element: <HomeRedirect /> },
  { path: 'login', element: <LoginPage /> },
  {
    element: <RequireSession />,
    children: [{
      element: <AgentChatProvider><WorkspaceLayout /></AgentChatProvider>,
      children: [
        {
          path: 'tickets',
          children: [
            { index: true, element: <TicketListPage /> },
            { path: 'new', element: <NewTicketPage /> },
            { path: ':ticketId', element: <TicketDetailPage /> },
          ],
        },
        {
          path: 'orders',
          children: [
            { index: true, element: <OrderListPage /> },
            { path: ':orderId', element: <OrderDetailPage /> },
          ],
        },
        {
          path: 'refunds',
          children: [
            { index: true, element: <RefundListPage /> },
            { path: 'new', element: <NewRefundPage /> },
            { path: ':refundId', element: <RefundDetailPage /> },
          ],
        },
        {
          path: 'exchanges',
          children: [
            { index: true, element: <ExchangeHubPage /> },
            { path: 'new', element: <NewExchangePage /> },
            { path: ':exchangeId', element: <ExchangeDetailPage /> },
          ],
        },
        {
          path: 'complaints',
          children: [
            { index: true, element: <ComplaintListPage /> },
            { path: 'new', element: <NewComplaintPage /> },
            { path: ':complaintId', element: <ComplaintDetailPage /> },
          ],
        },
        {
          path: 'knowledge',
          children: [
            { index: true, element: <KnowledgeListPage /> },
            { path: 'upload', element: <KnowledgeUploadPage /> },
            { path: ':documentId', element: <KnowledgeDetailPage /> },
          ],
        },
        { path: 'agent', element: <AgentPage /> },
        { path: 'agent/runs/:runId', element: <TraceConsolePage /> },
        { path: 'approvals', element: <ApprovalPage /> },
        { path: 'audit', element: <AuditLogPage /> },
        { path: '*', element: <NotFoundPage /> },
      ],
    }],
  },
]

export function AppRoutes() {
  return useRoutes(routes)
}
