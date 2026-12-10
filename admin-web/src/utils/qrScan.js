/** 扫一扫的二维码内容校验（ADR 0173）。
 *
 * 只接受**本站** `/qr-confirm` 的链接（带 t= 票据）：扫到商品码、外部网址、
 * 别的系统的二维码时一律当「不是本系统的登录码」，不把用户带去任意地址。
 */

const CONFIRM_PATH = '/qr-confirm'

/** @returns {string|null} 站内的 `/qr-confirm?...` 路径；不合格返回 null */
export function parseConfirmTarget(text, origin) {
  const raw = String(text || '').trim()
  if (!raw) return null
  let url = null
  try {
    url = new URL(raw, origin)
  } catch {
    return null
  }
  if (!url) return null
  if (origin && url.origin !== origin) return null
  const path = url.pathname.replace(/\/+$/, '')
  if (path !== CONFIRM_PATH) return null
  // 没有票据的 /qr-confirm 打不开任何东西，按非法码处理。
  if (!url.searchParams.get('t')) return null
  return `${CONFIRM_PATH}${url.search}`
}

export { CONFIRM_PATH }
