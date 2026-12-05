import { describe, expect, it, vi } from 'vitest'
import { SseParser } from './sseParser'

const encoder = new TextEncoder()

function pushText(parser: SseParser, text: string) {
  return parser.push(encoder.encode(text))
}

describe('SseParser', () => {
  it('解析一个完整事件', () => {
    const parser = new SseParser()
    const frames = pushText(
      parser,
      'id: 3\nevent: run_event\ndata: {"seq":3}\n\n',
    )
    expect(frames).toHaveLength(1)
    expect(frames[0]).toMatchObject({
      id: '3',
      event: 'run_event',
      data: ['{"seq":3}'],
      hasDataField: true,
    })
  })

  it('一个 chunk 中包含多个事件', () => {
    const parser = new SseParser()
    const frames = pushText(
      parser,
      'id: 1\ndata: a\n\nid: 2\ndata: b\n\n',
    )
    expect(frames.map((frame) => frame.id)).toEqual(['1', '2'])
  })

  it('一个事件跨多个 chunk 才完整', () => {
    const parser = new SseParser()
    expect(pushText(parser, 'id: 1\ndata: {"seq":')).toEqual([])
    const frames = pushText(parser, '1}\n\n')
    expect(frames).toHaveLength(1)
    expect(frames[0].data).toEqual(['{"seq":1}'])
  })

  it('多行 data 按协议用换行连接', () => {
    const parser = new SseParser()
    const frames = pushText(parser, 'data: first\ndata: second\n\n')
    expect(frames[0].data).toEqual(['first', 'second'])
    expect(frames[0].data.join('\n')).toBe('first\nsecond')
  })

  it('支持 CRLF 和孤立 CR 换行', () => {
    const parser = new SseParser()
    const frames = pushText(parser, 'id: 1\r\ndata: a\r\n\r\nid: 2\rdata: b\r\r')
    expect(frames.map((frame) => frame.id)).toEqual(['1', '2'])
    expect(frames.map((frame) => frame.data[0])).toEqual(['a', 'b'])
  })

  it('注释心跳不产生事件', () => {
    const parser = new SseParser()
    expect(pushText(parser, ': heartbeat\n\n')).toEqual([])
    expect(pushText(parser, ':\n\n')).toEqual([])
  })

  it('无 id 继承 last event ID', () => {
    const parser = new SseParser()
    pushText(parser, 'id: 5\ndata: a\n\n')
    const frames = pushText(parser, 'data: b\n\n')
    expect(frames[0].id).toBe('5')
    expect(parser.lastEventId).toBe('5')
  })

  it('空 id 重置 last event ID，且后续事件继续为空', () => {
    const parser = new SseParser()
    pushText(parser, 'id: 5\ndata: a\n\n')
    const reset = pushText(parser, 'id:\ndata: b\n\n')
    expect(reset[0].id).toBeNull()
    expect(parser.lastEventId).toBeNull()
    const following = pushText(parser, 'data: c\n\n')
    expect(following[0].id).toBeNull()
  })

  it('含 NUL 的 id 被忽略，保留原有 last event ID', () => {
    const parser = new SseParser()
    pushText(parser, 'id: 7\ndata: a\n\n')
    const ignored = pushText(parser, `id: bad\u0000id\ndata: b\n\n`)
    expect(ignored[0].id).toBe('7')
    expect(parser.lastEventId).toBe('7')
  })

  it('区分空 data 与没有 data 字段', () => {
    const parser = new SseParser()
    const empty = pushText(parser, 'data:\n\n')
    const absent = pushText(parser, 'event: run_event\n\n')
    expect(empty[0].hasDataField).toBe(true)
    expect(empty[0].data).toEqual([''])
    expect(absent[0].hasDataField).toBe(false)
    expect(absent[0].data).toEqual([])
  })

  it('只有注释的空帧不产生事件', () => {
    const parser = new SseParser()
    expect(pushText(parser, 'id: 1\ndata: a\n\n: ping\n\n')).toHaveLength(1)
  })

  it('解析 retry 字段', () => {
    const parser = new SseParser()
    const frames = pushText(parser, 'retry: 2500\ndata: a\n\n')
    expect(frames[0].retry).toBe(2500)
  })

  it('流结束时丢弃未闭合的帧', () => {
    const parser = new SseParser()
    expect(pushText(parser, 'id: 1\ndata: {"seq":1')).toEqual([])
    parser.finish()
    expect(parser.lastEventId).toBeNull()
  })

  it('完整帧后跟半截帧只交付完整帧', () => {
    const parser = new SseParser()
    const frames = pushText(parser, 'id: 1\ndata: a\n\nid: 2\ndata: b')
    expect(frames.map((frame) => frame.id)).toEqual(['1'])
    parser.finish()
  })

  it('中文 UTF-8 字符被拆成三个字节时仍能正确还原', () => {
    const parser = new SseParser()
    const bytes = encoder.encode('你')
    expect(bytes).toHaveLength(3)

    expect(pushText(parser, 'id: 1\ndata: ')).toEqual([])
    expect(parser.push(bytes.subarray(0, 1))).toEqual([])
    expect(parser.push(bytes.subarray(1, 2))).toEqual([])
    expect(parser.push(bytes.subarray(2, 3))).toEqual([])
    const frames = pushText(parser, '\n\n')
    expect(frames[0].data).toEqual(['你'])
  })

  it('finish 时执行 TextDecoder flush', () => {
    const decoder = new TextDecoder('utf-8')
    const decode = vi.spyOn(decoder, 'decode')
    const parser = new SseParser(decoder)
    parser.push(encoder.encode('id: 1\ndata: '))
    parser.push(new Uint8Array([0xe4, 0xbd]))
    parser.finish()
    expect(decode).toHaveBeenCalledWith()
  })
})

describe('SseParser CRLF 跨 chunk 边界', () => {
  it('字段行的 CRLF 被切在两个 chunk 时只产生一个事件', () => {
    const parser = new SseParser()

    expect(pushText(parser, 'event: status_changed\r')).toEqual([])
    const frames = pushText(parser, '\ndata: {"status":"running"}\r\n\r\n')

    expect(frames).toHaveLength(1)
    expect(frames[0].event).toBe('status_changed')
    expect(frames[0].data).toEqual(['{"status":"running"}'])
    expect(frames[0].hasDataField).toBe(true)
    expect(pushText(parser, '')).toEqual([])
  })

  it('空行分隔符的 CRLF 跨 chunk 时不提前 dispatch', () => {
    const parser = new SseParser()

    expect(pushText(parser, 'data: {"value":1}\r')).toEqual([])
    const frames = pushText(parser, '\n\r')
    expect(frames).toHaveLength(1)
    expect(frames[0].data).toEqual(['{"value":1}'])
    // 最后一个 chunk 的 LF 属于上一个 CRLF，不得再产生空行/事件
    expect(pushText(parser, '\n')).toEqual([])
  })

  it('连续两个事件的 CRLF 跨 chunk 时顺序正确且不重复', () => {
    const parser = new SseParser()

    expect(pushText(parser, 'id: 1\r\ndata: a\r')).toEqual([])
    const frames = pushText(parser, '\n\r\nid: 2\r')
    expect(frames).toHaveLength(1)
    expect(frames[0].id).toBe('1')
    expect(frames[0].data).toEqual(['a'])

    const rest = pushText(parser, '\ndata: b\r\n\r\n')
    expect(rest).toHaveLength(1)
    expect(rest[0].id).toBe('2')
    expect(rest[0].data).toEqual(['b'])
  })

  it('跨 chunk 的孤立 CR 按行结束符处理且不丢失后续字段', () => {
    const parser = new SseParser()

    expect(pushText(parser, 'data: first\r')).toEqual([])
    const frames = pushText(parser, 'data: second\n\n')

    expect(frames).toHaveLength(1)
    expect(frames[0].data).toEqual(['first', 'second'])
  })

  it('finish() 处理尾部尚未确认的 CR 且不重复 dispatch', () => {
    const parser = new SseParser()

    // 尾部的 CR 已按孤立 CR 结束 data 行，但没有空行，帧不应交付
    expect(pushText(parser, 'id: 1\ndata: a\r')).toEqual([])
    parser.finish()
    expect(parser.lastEventId).toBeNull()

    // 空行由孤立 CR 结束时，帧照常交付一次；finish 不得再交付一次
    const delivered = new SseParser()
    expect(pushText(delivered, 'data: b\r\r')).toHaveLength(1)
    delivered.finish()
    expect(delivered.lastEventId).toBeNull()
  })
})
