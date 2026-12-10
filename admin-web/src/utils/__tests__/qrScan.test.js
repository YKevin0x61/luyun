import { describe, expect, it } from 'vitest'
import { parseConfirmTarget } from '../qrScan'

const ORIGIN = 'https://shop.example.com'

describe('parseConfirmTarget（扫一扫只认本站登录码）', () => {
  it('接受本站 /qr-confirm 且带票据的链接', () => {
    expect(parseConfirmTarget('https://shop.example.com/qr-confirm?t=abc&p=staff', ORIGIN)).toBe(
      '/qr-confirm?t=abc&p=staff',
    )
    expect(parseConfirmTarget('https://shop.example.com/qr-confirm/?t=abc', ORIGIN)).toBe('/qr-confirm?t=abc')
  })

  it('接受相对路径（同源）', () => {
    expect(parseConfirmTarget('/qr-confirm?t=abc', ORIGIN)).toBe('/qr-confirm?t=abc')
  })

  it('拒绝别的站点，即使路径一样', () => {
    expect(parseConfirmTarget('https://evil.example/qr-confirm?t=abc', ORIGIN)).toBeNull()
  })

  it('拒绝本站其它页面与没有票据的确认页', () => {
    expect(parseConfirmTarget('https://shop.example.com/login', ORIGIN)).toBeNull()
    expect(parseConfirmTarget('https://shop.example.com/qr-confirm', ORIGIN)).toBeNull()
    expect(parseConfirmTarget('https://shop.example.com/qr-confirm?p=staff', ORIGIN)).toBeNull()
  })

  it('拒绝空串、商品码之类的纯文本', () => {
    expect(parseConfirmTarget('', ORIGIN)).toBeNull()
    expect(parseConfirmTarget('6901234567890', ORIGIN)).toBeNull()
    expect(parseConfirmTarget('随便一段文字', ORIGIN)).toBeNull()
  })
})
