import type { SseFrame } from './types'

/**
 * 增量 SSE 解析器。输入是原始字节，内部用流式 TextDecoder 还原 UTF-8，
 * 再按 SSE 协议逐行解析。lastEventId 是协议状态，跨帧保留。
 */
export class SseParser {
  private readonly decoder: TextDecoder
  private buffer = ''

  private eventType: string | null = null
  private dataLines: string[] = []
  private hasDataField = false
  private currentId: string | null = null
  private retryValue: number | null = null
  private frameTouched = false

  /**
   * 上一个 chunk 以 CR 结尾：这个 CR 可能只是 CRLF 的前半段。
   * 若下一个 chunk 以 LF 开头，必须把它当作同一个换行符吞掉，
   * 否则会被误判成空行，导致提前 dispatch 尚未完整的事件。
   */
  private pendingCr = false

  /** SSE 协议维护的 last event ID，与客户端恢复游标是两个不同的东西。 */
  private protocolLastEventId: string | null = null

  constructor(decoder: TextDecoder = new TextDecoder('utf-8')) {
    this.decoder = decoder
  }

  get lastEventId(): string | null {
    return this.protocolLastEventId
  }

  push(chunk: Uint8Array): SseFrame[] {
    this.buffer += this.decoder.decode(chunk, { stream: true })
    const frames: SseFrame[] = []

    // 上一个 chunk 末尾的 CR 只有在下一个字符是 LF 时才构成 CRLF：
    // 吞掉这个 LF，避免它被当成空行结束当前帧。若 buffer 仍为空
    // （例如刚好切在多字节字符中间），保留标记等下一个 chunk 再判断。
    if (this.pendingCr && this.buffer.length > 0) {
      this.pendingCr = false
      if (this.buffer.startsWith('\n')) {
        this.buffer = this.buffer.slice(1)
      }
    }

    while (this.buffer.length > 0) {
      let index = -1
      let separatorLength = 0
      for (let position = 0; position < this.buffer.length; position += 1) {
        const character = this.buffer[position]
        if (character === '\n') {
          index = position
          separatorLength = 1
          break
        }
        if (character === '\r') {
          index = position
          const next = this.buffer[position + 1]
          separatorLength = next === '\n' ? 2 : 1
          // CR 处于缓冲区末尾：LF 可能还在下一个 chunk 里，先记下待确认状态。
          if (next === undefined) {
            this.pendingCr = true
          }
          break
        }
      }
      if (index < 0) break

      const line = this.buffer.slice(0, index)
      this.buffer = this.buffer.slice(index + separatorLength)
      const frame = this.consumeLine(line)
      if (frame !== null) frames.push(frame)
    }

    return frames
  }

  /** 流结束时 flush decoder，未以空行结束的帧直接丢弃，不作为业务事件交付。 */
  finish(): void {
    this.buffer += this.decoder.decode()
    this.buffer = ''
    // 尾部残留的 CR 已在 push 中按孤立 CR 处理完毕，这里只需清理待确认标记，
    // 不会再次 dispatch，也不改变「未闭合帧直接丢弃」的既有规则。
    this.pendingCr = false
    this.resetFrame()
  }

  private consumeLine(line: string): SseFrame | null {
    if (line === '') {
      return this.dispatch()
    }
    if (line.startsWith(':')) {
      // 注释行（心跳）不参与字段，也不触发事件。
      return null
    }

    const colon = line.indexOf(':')
    const field = colon === -1 ? line : line.slice(0, colon)
    let value = colon === -1 ? '' : line.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)

    this.frameTouched = true
    if (field === 'event') {
      this.eventType = value
    } else if (field === 'data') {
      this.hasDataField = true
      this.dataLines.push(value)
    } else if (field === 'id') {
      // 含 NUL 的 id 整行忽略；空 id 是有效值，用于重置 lastEventId。
      if (!value.includes('\u0000')) this.currentId = value
    } else if (field === 'retry' && /^\d+$/.test(value)) {
      this.retryValue = Number(value)
    }
    return null
  }

  private dispatch(): SseFrame | null {
    if (!this.frameTouched) {
      this.resetFrame()
      return null
    }

    let effectiveId = this.protocolLastEventId
    if (this.currentId !== null) {
      this.protocolLastEventId = this.currentId === '' ? null : this.currentId
      effectiveId = this.protocolLastEventId
    }

    const frame: SseFrame = {
      id: effectiveId,
      event: this.eventType,
      data: this.dataLines.slice(),
      hasDataField: this.hasDataField,
      retry: this.retryValue,
    }
    this.resetFrame()
    return frame
  }

  private resetFrame(): void {
    this.eventType = null
    this.dataLines = []
    this.hasDataField = false
    this.currentId = null
    this.retryValue = null
    this.frameTouched = false
  }
}
