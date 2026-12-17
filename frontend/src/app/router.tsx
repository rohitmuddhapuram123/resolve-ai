import { PortalAccess } from '../components/PortalAccess'
import { createBrowserRouter } from 'react-router'
import { AppLayout } from '../components/AppLayout'
import { AdminDashboard } from '../features/admin/AdminDashboard'
import { CustomerPortal } from '../features/customer/CustomerPortal'
import { LandingPage } from '../features/landing/LandingPage'

export const router = createBrowserRouter([
  {
    element: <AppLayout />,
    children: [
      { index: true, element: <LandingPage />, handle: { title: 'Home' } },
      { path: 'customer', element: <PortalAccess role="customer"><CustomerPortal /></PortalAccess>, handle: { title: 'Customer portal' } },
      { path: 'admin', element: <PortalAccess role="admin"><AdminDashboard /></PortalAccess>, handle: { title: 'Admin dashboard' } },
      {
        path: '*',
        element: <h1>Page not found</h1>,
        handle: { title: 'Page not found' },
      },
    ],
  },
])
