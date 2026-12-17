import { useAdminDashboard } from './useAdminDashboard'
import { useEffect, useRef } from 'react'
import { useSearchParams } from 'react-router'
import { StateNotice } from '../../components/StateNotice'
import { AuditList, CaseDetail, RecordedStatus, Timestamp } from './CaseDetail'
import type { DashboardState } from './viewModels'
import './adminDashboard.css'

const notices = {
  'integration-pending': ['Integration pending', 'Cases and commitments will appear here once secure admin access is connected.'],
  unavailable: ['Data unavailable', 'The dashboard cannot retrieve the required records.'],
  loading: ['Loading dashboard', 'Retrieving cases and commitments.'],
  empty: ['Queue empty', 'There are no cases to review.'],
  error: ['Dashboard unavailable', 'We couldn’t retrieve the queue. Try again later.'],
  unauthorized: ['Admin access required', 'Use an authorized administrator account to view cases.'],
}

export function AdminDashboard() {
  return <AdminDashboardView state={useAdminDashboard()} />
}

export function AdminDashboardView({ state }: { state: DashboardState }) {
  const data = 'data' in state ? state.data : null
  const stats = data?.stats
  const [params, setParams] = useSearchParams()
  const status = params.get('status') ?? ''
  const cases = data?.cases ?? []
  const statuses = [...new Set(cases.map(item => item.status).filter(Boolean))]
  const rows = cases.filter(item => !status || item.status === status)
  const selected = rows.find(item => item.id === params.get('case'))
  const previous = useRef(selected?.id)
  const queue = useRef<HTMLUListElement>(null)
  const filter = useRef<HTMLSelectElement>(null)

  useEffect(() => {
    if (!data) return
    const last = previous.current
    previous.current = selected?.id
    if (last === selected?.id) return
    if (selected) {
      document.getElementById('desk-title')?.focus()
    } else if (document.activeElement !== filter.current) {
      const trigger = Array.from(queue.current?.querySelectorAll('button') ?? [])
        .find(button => button.value === last)
      ;(trigger ?? filter.current)?.focus()
    }
  }, [selected, data])

  function navigate(key: 'case' | 'status', value: string) {
    const next = new URLSearchParams(params)
    next.delete('case')
    if (value) next.set(key, value)
    else next.delete(key)
    setParams(next)
  }

  return (
    <div className="admin-desk">
      <h1>Admin dashboard</h1>
      {state.kind === 'stale' && (
        <div role="status" className="desk-warning">Updates paused. Showing records from <Timestamp value={state.asOf} />.</div>
      )}
      {state.kind !== 'ready' && state.kind !== 'stale' && (
        <StateNotice title={notices[state.kind][0]} description={notices[state.kind][1]}
          announcement="polite" tone={state.kind === 'error' ? 'error' : 'info'} />
      )}
      {(data || state.kind === 'integration-pending') && (
        <dl className="desk-stats" aria-label="Dashboard statistics">
          <div><dt>Active cases</dt><dd>{stats?.active ?? 'Unavailable'}</dd></div>
          <div><dt>Escalated</dt><dd>{stats?.escalated ?? 'Unavailable'}</dd></div>
          <div><dt>Verified resolutions</dt><dd>{stats?.verified ?? 'Unavailable'}</dd></div>
        </dl>
      )}
      {data && (
        <div className="desk-grid">
          <section aria-labelledby="desk-queue">
            <div className="desk-line">
              <h2 id="desk-queue">Case queue</h2>
              <label>Status
                <select ref={filter} value={status} onChange={e => navigate('status', e.target.value)}>
                  <option value="">All statuses</option>
                  {status && !statuses.includes(status) && <option value={status}>Unavailable</option>}
                  {statuses.map(value => <option key={value}>{value}</option>)}
                </select>
              </label>
            </div>
            <p role="status">{rows.length} {rows.length === 1 ? 'case' : 'cases'} shown</p>
            <ul ref={queue} className="desk-queue">
              {rows.map(row => (
                <li key={row.id}>
                  <button type="button" value={row.id} aria-current={selected === row ? 'true' : undefined}
                    onClick={() => selected === row ? document.getElementById('desk-title')?.focus() : navigate('case', row.id)}>
                    <span className="desk-line"><strong>{row.issue}</strong><RecordedStatus status={row.status} /></span>
                    <span className="desk-line"><span>{row.id}</span><span>{row.priority} priority</span></span>
                  </button>
                </li>
              ))}
            </ul>
          </section>
          {selected ? <CaseDetail item={selected} onReturn={() => navigate('case', '')} /> : (
            <section>
              <h2>Case detail</h2>
              <p>{params.has('case') ? 'Case unavailable in this queue.' : 'Select a case to review commitments and evidence.'}</p>
            </section>
          )}
          <section className="desk-activity">
            <h2>Recent agent activity</h2>
            {data.activityUnavailable ? <p>Activity unavailable.</p> : <AuditList entries={data.activity} />}
          </section>
        </div>
      )}
    </div>
  )
}
