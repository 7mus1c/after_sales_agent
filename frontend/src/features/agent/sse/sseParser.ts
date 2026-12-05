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
          separatorLength = this.buffer[position + 1] === '\n' ? 2 : 1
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
