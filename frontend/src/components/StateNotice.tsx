import type { StatusTone } from './StatusBadge'

interface StateNoticeProps {
  title: string
  description?: string
  tone?: StatusTone
  announcement?: 'off' | 'polite' | 'assertive'
  action?: {
    label: string
    onClick: () => void
    disabled?: boolean
  }
}

export function StateNotice({
  title,
  description,
  tone = 'neutral',
  announcement = 'off',
  action,
}: StateNoticeProps) {
  return (
    <div className="state-notice" data-tone={tone}>
      <div className="state-notice-content" aria-live={announcement} aria-atomic="true">
        <p className="state-notice-title">{title}</p>
        {description && <p>{description}</p>}
      </div>
      {action && (
        <button
          className="state-notice-action"
          type="button"
          disabled={action.disabled}
          onClick={action.onClick}
        >
          {action.label}
        </button>
      )}
    </div>
  )
}
