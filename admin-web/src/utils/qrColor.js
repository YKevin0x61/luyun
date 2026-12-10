/** 二维码画布颜色归一化（ADR 0173）。
 *
 * qrcode 库的 `color.dark/light` 只认 hex，传 'black' 这种具名色会直接抛
 * `Invalid hex color`，画布整块空着。令牌层给的是 CSS 颜色（可能带变量、可能是
 * 具名色或三元组写法），所以这里先折算成 #rrggbb；折算不出来返回 null，
 * 调用方就干脆不传 color，让库用默认的黑白 —— 二维码永远画得出来。
 */

const HEX3 = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i
const HEX6 = /^#[0-9a-f]{6}$/i
const RGB_RE = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)$/i

function channelToHex(n) {
  return Number(n).toString(16).padStart(2, '0')
}

export function toHexColor(value) {
  const raw = String(value ?? '').trim()
  if (!raw) return null
  const short = raw.match(HEX3)
  if (short) {
    return `#${short[1]}${short[1]}${short[2]}${short[2]}${short[3]}${short[3]}`.toLowerCase()
  }
  if (HEX6.test(raw)) return raw.toLowerCase()
  // 带变量的写法没解析价值，先问浏览器认不认这个 CSS 颜色。
  if (typeof document === 'undefined' || typeof getComputedStyle !== 'function') return null
  if (typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && !CSS.supports('color', raw)) {
    return null
  }
  const probe = document.createElement('span')
  probe.style.color = raw
  if (!probe.style.color) return null
  const host = document.body || document.documentElement
  if (host) host.appendChild(probe)
  const resolved = getComputedStyle(probe).color
  if (host && probe.parentNode === host) host.removeChild(probe)
  const rgb = String(resolved || '').match(RGB_RE)
  if (!rgb) return null
  // 半透明的纸/墨扫不出来（相机对不齐白底），当作不可用。
  if (rgb[4] !== undefined && Number(rgb[4]) < 0.98) return null
  return `#${channelToHex(rgb[1])}${channelToHex(rgb[2])}${channelToHex(rgb[3])}`
}
