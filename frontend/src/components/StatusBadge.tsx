export type StatusTone = 'neutral' | 'info' | 'success' | 'warning' | 'error'

interface StatusBadgeProps {
  label: string
  tone?: StatusTone
}

export function StatusBadge({ label, tone = 'neutral' }: StatusBadgeProps) {
  return <span className="status-badge" data-tone={tone}>{label}</span>
}
