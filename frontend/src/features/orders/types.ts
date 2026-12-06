/** 订单状态文案，与后端 OrderStatus 一致；未知状态回退展示原始值。 */
export const orderStatuses: Record<string, string> = {
  paid: '已支付',
  shipped: '已发货',
  delivered: '已签收',
  completed: '已完成',
  cancelled: '已取消',
}

/** 物流标准状态文案，与后端 LogisticsStatus 一致。 */
export const logisticsStatuses: Record<string, string> = {
  created: '已创建',
  picked_up: '已揽收',
  in_transit: '运输中',
  out_for_delivery: '派送中',
  delivered: '已签收',
  exception: '物流异常',
  returned: '已退回',
  unknown: '未知',
}

export interface OrderItem {
  id: string
  product_id: string
  sku: string
  name: string
  quantity: number
  /** Decimal 以字符串返回，前端不做浮点计算。 */
  unit_price: string
}

export interface Order {
  id: string
  order_no: string
  status: string
  currency: string
  total_amount: string
  refunded_amount: string
  paid_at: string | null
  created_at: string
  items: OrderItem[]
}

export interface OrderPage {
  items: Order[]
  total: number
  page: number
  page_size: number
}

/** 物流轨迹事件结构由供应商决定，前端只展示已知的 at/status 字段。 */
export interface LogisticsEvent {
  at?: string
  status?: string
  [key: string]: unknown
}

export interface Logistics {
  order_id: string
  order_no: string
  carrier: string
  tracking_no: string | null
  status: string
  raw_status: string | null
  status_recognized: boolean
  events: LogisticsEvent[]
}
