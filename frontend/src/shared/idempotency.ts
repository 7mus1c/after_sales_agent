/**
 * 生成稳定的幂等键，用于创建退款、换货等有副作用的请求。
 * 同一个表单实例复用同一个键，网络失败重试不会重复创建业务单据。
 */
export function newIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `key-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`
}
