/**
 * 金额统一按后端返回的 Decimal 字符串处理，前端不做浮点运算，避免精度丢失。
 */

/** 展示金额：后端 Decimal 序列化为字符串（如 "199.00"）。 */
export function formatAmount(value: string, currency: string): string {
  return `${value} ${currency}`
}

/** 允许最多两位小数的正金额字符串；拒绝空值、0、负数与科学计数法。 */
export function isPositiveAmountInput(value: string): boolean {
  const trimmed = value.trim()
  if (!/^\d{1,12}(\.\d{1,2})?$/.test(trimmed)) return false
  return !/^0+(\.0{1,2})?$/.test(trimmed)
}
