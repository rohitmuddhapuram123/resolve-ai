import { useEffect, useRef, useState } from 'react'
import { NavLink, Outlet, useLocation, useMatches } from 'react-router'

export function AppLayout() {
  const main = useRef<HTMLElement>(null)
  const [inputMethod, setInputMethod] = useState<'keyboard' | 'pointer'>('keyboard')
  const { pathname } = useLocation()
  const previousPath = useRef(pathname)
  const handle = useMatches().at(-1)?.handle as { title?: string } | undefined
  const pageTitle = handle?.title
  const isCustomerRoute = /^\/customer(?:\/|$)/i.test(pathname)

  useEffect(() => {
    document.title = pageTitle ? `${pageTitle} | ResolveAI` : 'ResolveAI'

    if (previousPath.current !== pathname) {
      previousPath.current = pathname
      main.current?.focus()
    }
  }, [pageTitle, pathname])

  return (
    <div
      className="app-shell"
      data-theme={isCustomerRoute ? 'light' : 'dark'}
      data-input={inputMethod}
      onKeyDownCapture={() => setInputMethod('keyboard')}
      onPointerDownCapture={() => setInputMethod('pointer')}
    >
      <a className="skip-link" href="#main-content">Skip to content</a>
      <header className="app-header">
        <nav aria-label="Main" className="app-container app-nav">
          <NavLink to="/" end className="app-nav-link app-wordmark" aria-label="ResolveAI home">
            <svg viewBox="0 0 24 24" fill="none" aria-hidden="true" focusable="false">
              <path
                d="M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-5M8 11l4 4 9-10"
                stroke="currentColor"
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            ResolveAI
          </NavLink>
          <div className="app-nav-links">
            <NavLink to="/customer" className="app-nav-link">Customer portal</NavLink>
            <NavLink to="/admin" className="app-nav-link">Admin dashboard</NavLink>
          </div>
        </nav>
      </header>
      <main id="main-content" ref={main} tabIndex={-1} className="app-container app-main">
        <Outlet />
      </main>
    </div>
  )
}
