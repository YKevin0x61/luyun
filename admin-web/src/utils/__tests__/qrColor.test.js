import { describe, expect, it } from 'vitest'
import { toHexColor } from '../qrColor'

describe('toHexColor（二维码颜色归一化）', () => {
  it('把三位 hex 展开成六位', () => {
    expect(toHexColor('#abc')).toBe('#aabbcc')
  })

  it('六位 hex 统一小写、容忍首尾空格', () => {
    expect(toHexColor('#A0B1C2')).toBe('#a0b1c2')
    expect(toHexColor(' #0B0F14 ')).toBe('#0b0f14')
  })

  it('空值返回 null（调用方据此不传 color）', () => {
    expect(toHexColor('')).toBeNull()
    expect(toHexColor(null)).toBeNull()
    expect(toHexColor(undefined)).toBeNull()
  })

  it('解析不了的写法返回 null，绝不把原串丢给 qrcode 库', () => {
    expect(toHexColor('var(--qr-ink)')).toBeNull()
    expect(toHexColor('x'.repeat(80))).toBeNull()
    // jsdom 没有真实渲染：具名色要么解析成 hex，要么判为不可用，两者都可接受
    expect([null, '#000000']).toContain(toHexColor('black'))
  })
})
