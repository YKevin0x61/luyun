/** 扫码登录（ADR 0173）的前端契约：建票 / 轮询 / 领取 / 手机确认。
 *
 *  两端共用这一个模块：
 *  - **展示端**（电脑浏览器）在登录页的「扫码登录」面板里建票、轮询、领会话；
 *  - **扫码端**（手机浏览器）在 `/qr-confirm` 里读票、扫码锁票、确认或拒绝。
 *
 *  **会话只落在展示端**：手机确认只改票据状态，真正的 `Set-Cookie` 发生在电脑那一次
 *  `POST /tickets/{id}/status` 的响应里。所以这里每条请求都带 `credentials: 'include'`
 *  —— 少了它浏览器会丢掉 `Set-Cookie`，表现是「手机说登录成功、电脑一直待确认」。
 *
 *  错误判据用 **HTTP 状态码**，不用文案（文案会改字）：
 *  - 404 票不存在（或 claim_secret 不对，服务端故意同码，不给探测留口子）
 *  - 410 已过期
 *  - 409 已经不能再用了（被取消 / 已被领走）
 *  - 403 身份与票的 purpose 不符
 *  - 401 确认页需要先登录
 *  - 429 建票太频繁
 *  - 503 后端数据库没就绪
 */

/** 轮询间隔。1.5 秒：比 SSE/WS 简单一档，门店内网下足够跟手。 */
export const QR_POLL_INTERVAL_MS = 1500

/** 建票 / 确认这类一次性动作的超时：站着等结果，给足 8 秒。 */
const REQUEST_TIMEOUT_MS = 8000
/** 轮询的超时比间隔长得多，但并不无限挂：假死的 AP 会让请求永不返回。 */
const POLL_TIMEOUT_MS = 6000

const API_BASE = '/api/login-qr'

/** 票据在 sessionStorage 里的键：按身份分开，两个 Tab 各记各的。 */
const STORAGE_KEY = 'luyun.loginQr.ticket'

function parseDetail(data) {
  if (!data || typeof data !== 'object') return ''
  const detail = data.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && detail.length) {
    return detail.map((item) => item.msg || String(item)).join('；')
  }
  return ''
}

async function request(path, { method = 'GET', body, timeoutMs = REQUEST_TIMEOUT_MS } = {}) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  let res
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      // 领取会话那一次靠这个把 Set-Cookie 收下来。
      credentials: 'include',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    })
  } catch (err) {
    const error = new Error(
      err && err.name === 'AbortError' ? '网络太慢，请稍后重试' : '网络连不上，请检查网络后重试',
    )
    // offline 标记：调用方据此区分「网络层失败」与「服务端拒绝」。轮询遇到它只提示
    // 「重试中」，不能把二维码判成过期 —— 断网不等于票没了。
    error.offline = true
    throw error
  } finally {
    clearTimeout(timer)
  }
  const contentType = res.headers.get('content-type') || ''
  const data = contentType.includes('application/json')
    ? await res.json().catch(() => null)
    : await res.text()
  if (!res.ok) {
    const message = parseDetail(data) || (typeof data === 'string' ? data : '') || '请求失败'
    const error = new Error(message)
    error.status = res.status
    // 429 的等待秒数由服务端给（Retry-After），面板据此倒计时；没给就按 30 秒估。
    const retryAfter = Number(res.headers.get('retry-after'))
    if (Number.isFinite(retryAfter) && retryAfter > 0) error.retryAfter = retryAfter
    throw error
  }
  return data
}

/** 扫码登录的总开关与参数。关掉时也回 200，`enabled` 为 false。 */
export function fetchQrConfig() {
  return request('/config')
}

/**
 * 建票。返回 `{ticket_id, claim_secret, purpose, ttl_seconds, expires_at, confirm_path}`。
 *
 * `claim_secret` 是**领取凭据**：只有建票的那台电脑有，手机拿不到（二维码里只有
 * `ticket_id`）。少了它，别人看到屏幕上的码就能抢先把这张票领走。
 */
export function createQrTicket(purpose) {
  return request('/tickets', { method: 'POST', body: { purpose } })
}

/**
 * 轮询票的状态。**确认后的第一次调用会顺带把会话 cookie 写进这个响应**。
 *
 * `remember` 只在领取那一次有意义：与密码登录的「保持登录」同一口径
 * （管理端长期 / 员工端永久档），不勾就是班次级会话。
 */
export function pollQrTicket(ticketId, claimSecret, remember = false) {
  return request(`/tickets/${encodeURIComponent(ticketId)}/status`, {
    method: 'POST',
    body: { claim_secret: claimSecret, remember: Boolean(remember) },
    timeoutMs: POLL_TIMEOUT_MS,
  })
}

/** 确认页读票。未登录也回 200，`identity` 为 null、`signed_in_kinds` 为空。 */
export function peekQrTicket(ticketId) {
  return request(`/tickets/${encodeURIComponent(ticketId)}/peek`)
}

/** 扫码端锁票（pending → scanned）。身份与票的 purpose 不符时 403 且票不动。 */
export function scanQrTicket(ticketId) {
  return request(`/tickets/${encodeURIComponent(ticketId)}/scan`, { method: 'POST' })
}

/** 扫码端确认（scanned → confirmed）。只有锁票的那个人能确认。 */
export function confirmQrTicket(ticketId) {
  return request(`/tickets/${encodeURIComponent(ticketId)}/confirm`, { method: 'POST' })
}

/** 扫码端拒绝：等价于取消，电脑那边看到 `cancelled` 并停下轮询。 */
export function rejectQrTicket(ticketId) {
  return request(`/tickets/${encodeURIComponent(ticketId)}/reject`, { method: 'POST' })
}

/** 展示端取消。凭 claim_secret，不需要会话（这台电脑此刻还没登录）。 */
export function abortQrTicket(ticketId, claimSecret) {
  return request(`/tickets/${encodeURIComponent(ticketId)}/abort`, {
    method: 'POST',
    body: { claim_secret: claimSecret },
  })
}

/** 二维码里的地址：配了 `ADMIN_BASE_URL` 就用它，否则用当前站点的 origin。
 *
 *  反代后面的 `request.base_url` 可能是 `http://127.0.0.1:8000`，手机扫了打不开 ——
 *  所以服务端只回配置值，空串时由浏览器自己补（它拿到的 origin 一定能打开）。
 */
export function qrTargetUrl(config, confirmPath) {
  const base = (config && config.base_url) || ''
  const origin = base || (typeof window !== 'undefined' ? window.location.origin : '')
  return `${String(origin).replace(/\/+$/, '')}${confirmPath}`
}

/**
 * 票据的本地留档：刷新页面后还能接着轮询，不必重新建票。
 *
 * 存 sessionStorage 而不是 localStorage：它是**这台电脑这一次登录**的临时凭据，
 * 关掉标签页就该作废（票本身 120 秒后也会过期）。
 */
export function savePendingTicket(ticket) {
  if (typeof window === 'undefined' || !window.sessionStorage) return
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(ticket))
  } catch {
    // 隐私模式下 sessionStorage 可能直接抛；恢复不了就是刷新后重新建票，不影响主流程。
  }
}

/** 读出留档的票；过期的不返回（省掉一次注定 410 的请求）。 */
export function loadPendingTicket(purpose, now = Date.now()) {
  if (typeof window === 'undefined' || !window.sessionStorage) return null
  let raw
  try {
    raw = window.sessionStorage.getItem(STORAGE_KEY)
  } catch {
    return null
  }
  if (!raw) return null
  let ticket
  try {
    ticket = JSON.parse(raw)
  } catch {
    return null
  }
  if (!ticket || !ticket.ticket_id || !ticket.claim_secret) return null
  if (purpose && ticket.purpose !== purpose) return null
  const expiresAt = Date.parse(ticket.expires_at || '')
  if (!Number.isFinite(expiresAt) || expiresAt <= now) return null
  return ticket
}

export function clearPendingTicket() {
  if (typeof window === 'undefined' || !window.sessionStorage) return
  try {
    window.sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    // 同上：清不掉也不算错，票会自己过期。
  }
}
