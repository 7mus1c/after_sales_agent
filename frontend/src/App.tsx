import { BrowserRouter } from 'react-router'
import { AppRoutes } from './app/routes'
import { SessionProvider } from './features/auth/SessionProvider'

export default function App() {
  return (
    <BrowserRouter>
      <SessionProvider>
        <AppRoutes />
      </SessionProvider>
    </BrowserRouter>
  )
}
