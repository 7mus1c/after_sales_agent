import { Link, Navigate, useLocation, useRoutes } from 'react-router'
import type { RouteObject } from 'react-router'
import { AgentChatProvider } from '../features/agent/AgentChatProvider'
import { AgentPage } from '../features/agent/AgentPage'
import { ApprovalPage } from '../features/agent/ApprovalPage'
import { LoginPage } from '../features/auth/LoginPage'
import { RequireSession } from '../features/auth/RequireSession'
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
        { path: 'agent', element: <AgentPage /> },
        { path: 'approvals', element: <ApprovalPage /> },
        { path: '*', element: <NotFoundPage /> },
      ],
    }],
  },
]

export function AppRoutes() {
  return useRoutes(routes)
}
