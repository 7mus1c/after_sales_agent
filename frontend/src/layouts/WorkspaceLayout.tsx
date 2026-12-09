import { NavLink, Outlet, useNavigate } from 'react-router'
import { useSession } from '../features/auth/session'
import { Brand } from '../shared/Brand'
import './workspace.css'

export function WorkspaceLayout() {
  const { logOut } = useSession()
  const navigate = useNavigate()

  function exitWorkspace() {
    logOut()
    navigate('/login', { replace: true })
  }

  return <div className="workspace">
    <aside className="sidebar">
      <Brand />
      <nav aria-label="工作台导航">
        <NavLink to="/tickets">工单管理</NavLink>
        <NavLink to="/orders">订单管理</NavLink>
        <NavLink to="/refunds">退款管理</NavLink>
        <NavLink to="/exchanges">换货管理</NavLink>
        <NavLink to="/complaints">投诉管理</NavLink>
        <NavLink to="/knowledge">知识库</NavLink>
        <NavLink to="/agent">Agent 助手</NavLink>
        <NavLink to="/approvals">审批中心</NavLink>
        <NavLink to="/audit">审计日志</NavLink>
      </nav>
      <button className="logout" onClick={exitWorkspace}>退出登录</button>
    </aside>
    <main className="content"><Outlet /></main>
  </div>
}
