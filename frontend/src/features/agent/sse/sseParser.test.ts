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
