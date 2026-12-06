import './afterSales.css'

export type StatusTone = 'neutral' | 'info' | 'warning' | 'success' | 'danger'

/** 售后业务统一的状态徽章：只改变视觉，不改变后端返回的状态语义。 */
export function StatusChip({
  label,
  tone = 'neutral',
  testId,
}: {
  label: string
  tone?: StatusTone
  testId?: string
}) {
  return (
    <span className={`status tone-${tone}`} data-testid={testId}>
      {label}
    </span>
  )
}
