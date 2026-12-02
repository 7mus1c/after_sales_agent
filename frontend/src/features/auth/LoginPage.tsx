import { useState } from 'react'
import type { FormEvent } from 'react'
import { Navigate, useLocation } from 'react-router'
import { Brand } from '../../shared/Brand'
import { errorMessage } from '../../shared/http'
import { signIn } from './api'
import { useSession } from './session'
import './login.css'

export function LoginPage() {
  const { token, logIn, expired } = useSession()
  const { state } = useLocation()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    try {
      const result = await signIn({
        tenant_code: String(form.get('tenant_code')).trim(),
        username: String(form.get('username')).trim(),
        password: String(form.get('password')),
      })
      logIn(result.access_token)
    } catch (error) {
      setError(errorMessage(error))
    } finally {
      setBusy(false)
    }
  }

  if (token) return <Navigate to={state?.from ?? '/tickets'} replace />

  return <main className="login-layout">
    <section className="login-card">
      <Brand />
      <h1>登录工作台</h1>
      <p className="muted">使用租户账号查看工单和使用 Agent 助手。</p>
      <form onSubmit={submit} className="form">
        <label>租户编码<input name="tenant_code" required maxLength={50} autoCapitalize="none" /></label>
        <label>用户名<input name="username" required minLength={3} maxLength={50} autoComplete="username" /></label>
        <label>密码<input name="password" type="password" required minLength={8} maxLength={128} autoComplete="current-password" /></label>
        {(error || expired) && <p role="alert" className="alert">{error || '会话已过期，请重新登录。'}</p>}
        <button className="primary" disabled={busy}>{busy ? '正在登录…' : '登录'}</button>
      </form>
    </section>
  </main>
}
