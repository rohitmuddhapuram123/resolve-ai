import { optional } from '../../api/client'
import { useMemo } from 'react'
import { useSearchParams } from 'react-router'
import { usePolling, type Client } from '../../api/usePolling'
import type { CaseRecord, DashboardState } from './viewModels'

async function dashboard(api: Client, selected: string | null) {
  const [rows, stats, grouped] = await Promise.all([api.cases(), optional(api.stats()), optional(api.commitments())])
  const cases = await Promise.all(rows.map(async (row): Promise<CaseRecord> => {
    const active = row.id === selected
    const [detail, events] = active
      ? await Promise.all([optional(api.detail(row.id)), optional(api.timeline(row.id))])
      : [row, []] as const
    const item = detail ?? row
    return {
      detailUnavailable: !detail, commitmentsUnavailable: !grouped, timelineUnavailable: !events,
      id: item.id, issue: item.issue_type.replaceAll('_', ' '), priority: item.priority ?? 'Unknown',
      order: item.order_id, status: item.status, owner: item.assigned_agent ?? 'Unassigned',
      evidence: { kind: 'unavailable' },
      commitments: (grouped?.get(row.id) ?? []).map(c => ({
        id: c.id, action: c.promised_action, responsible: c.responsible_party,
        due: c.due_at, nextCheck: c.next_check_at, status: c.status ?? 'Status unavailable', reminders: c.reminder_count,
      })),
      timeline: (events ?? []).map(e => ({
        id: e.id, agent: e.agent_name, at: e.created_at, summary: e.decision_summary ?? 'Summary unavailable',
      })),
    }
  }))
  return { cases, stats: stats ?? null, activity: [], activityUnavailable: true }
}

export function useAdminDashboard(): DashboardState {
  const [params] = useSearchParams()
  const id = params.get('case')
  const load = useMemo(() => (api: Client) => dashboard(api, id), [id])
  const result = usePolling('admin', load)
  if (result.kind === 'ready' && !result.data.cases.length && !result.data.stats && !result.data.activity.length) {
    return { kind: 'empty' }
  }
  return result
}
