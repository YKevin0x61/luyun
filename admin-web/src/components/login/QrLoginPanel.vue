<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import QRCode from 'qrcode'
import { loadLoginPrefs, saveLoginPrefs } from '../../utils/loginPrefs'
import { toHexColor } from '../../utils/qrColor'
import {
  QR_POLL_INTERVAL_MS,
  abortQrTicket,
  clearPendingTicket,
  createQrTicket,
  fetchQrConfig,
  loadPendingTicket,
  pollQrTicket,
  qrTargetUrl,
  savePendingTicket,
} from '../../utils/loginQr'

/** 「扫码登录」面板（ADR 0173）：电脑这一端的全部逻辑。
 *
 *  **只负责把会话领到这台电脑上**：二维码里只有 ticket_id，claim_secret 留在本机
 *  （建票响应 -> sessionStorage），手机拿不到。领取发生在电脑自己的轮询响应里，
 *  所以 cookie 一定落在展示端。领取成功后 emit logged-in，由登录页按现有落点跳走
 *  —— 本组件不认识路由，也不碰 setAuthLoggedIn。
 *
 *  状态（stage）与用户看到的四态一一对应：
 *  - loading  正在建票 / 恢复上次的票
 *  - waiting  待扫码（二维码可扫、倒计时在走）
 *  - scanned  已扫码、待手机确认
 *  - expired  已过期（变灰 + 刷新按钮）
 *  另有 cancelled（取消 / 手机拒绝）、error（建票失败或票被别处领走）。
 */
const props = defineProps({
  /** 'admin' | 'staff' —— 与登录页的两个 Tab 同一份取值。 */
  purpose: { type: String, required: true },
})
const emit = defineEmits(['logged-in', 'close'])

const stage = ref('loading')
const errorText = ref('')
const ticket = ref(null)
const config = ref(null)
const canvasRef = ref(null)
const remaining = ref(0)
const scannedBy = ref(null)
const networkTrouble = ref(false)
const busy = ref(false)
// 画布绘制失败后，轮询回来的 pending 不能把界面「救」回 waiting —— 那会变成一张空白码配倒计时。
const drawFailed = ref(false)
// 「保持登录」与密码栏的「记住密码」是同一份偏好：它决定领到的是哪一种会话档位
// （管理端长期 / 员工端永久档 vs 班次级），不是两件事，没必要让人勾两次。
const remember = ref(loadLoginPrefs(props.purpose).remember)

let pollTimer = null
let tickTimer = null
let cooldownTimer = null
// 建票被限流后要不要到点自动重试一次：面板刚打开就撞上限流时，人不用自己盯秒表。
let retryAfterCooldown = false
let alive = true

const dimmed = computed(() => ['expired', 'cancelled', 'error', 'scanned'].includes(stage.value))
const isPending = computed(() => stage.value === 'waiting' || stage.value === 'scanned')
// 收尾三态（过期 / 取消 / 出错）的解释已经画在二维码遮罩上，下面那行状态文字就不再重复一遍。
const isTerminal = computed(() => ['expired', 'cancelled', 'error'].includes(stage.value))
// 限流倒计时：按钮上直接写还剩多少秒，比让人对着「请稍后再试」反复点更有用。
const cooldown = ref(0)
const refreshLabel = computed(() =>
  cooldown.value > 0 ? `${cooldown.value} 秒后可刷新` : '刷新二维码',
)
const errorHint = computed(() => {
  if (stage.value !== 'error') return ''
  if (cooldown.value > 0) return `创建太频繁，请 ${cooldown.value} 秒后再试`
  return errorText.value
})

const statusText = computed(() => {
  if (stage.value === 'loading') return '正在生成二维码…'
  if (stage.value === 'scanned') {
    if (networkTrouble.value) return '已扫码，网络不稳，正在重试…'
    return scannedBy.value
      ? scannedBy.value + ' 已扫码，请在手机上确认'
      : '已扫码，请在手机上确认'
  }
  if (stage.value === 'waiting') {
    if (networkTrouble.value) return '网络不稳，正在重试…'
    return '打开手机相机扫一扫，扫码后请在手机上确认'
  }
  if (stage.value === 'expired') return '二维码已过期，请刷新后重新扫码'
  if (stage.value === 'cancelled') return '本次扫码登录已取消'
  return errorText.value || '二维码用不了了，请刷新重试'
})

// ── 生命周期 ────────────────────────────────────────────────────────────────

onMounted(() => {
  void start()
})

onBeforeUnmount(() => {
  alive = false
  stopPolling()
  stopTicking()
  stopCooldown()
})

async function start() {
  busy.value = true
  errorText.value = ''
  try {
    config.value = await loadConfig()
    // 刷新页面后接着用同一张票：不必每按一次 F5 就换一张（换票会把手机上刚打开的
    // 确认页作废）。过期的票在 loadPendingTicket 里就被滤掉了。
    const saved = loadPendingTicket(props.purpose)
    if (saved) {
      await adoptTicket(saved)
    } else {
      await createTicket()
    }
  } catch (err) {
    if (!alive) return
    handleCreateFailure(err)
  } finally {
    busy.value = false
  }
}

async function loadConfig() {
  try {
    return await fetchQrConfig()
  } catch {
    // 拿不到配置不算失败：建票那条请求自己会报错。给个空配置，二维码地址回落到
    // window.location.origin。
    return { enabled: true, ttl_seconds: 120, claim_window_seconds: 60, base_url: '' }
  }
}

// ── 建票 / 接管票 ───────────────────────────────────────────────────────────

async function createTicket() {
  const data = await createQrTicket(props.purpose)
  await adoptTicket({ ...data, purpose: props.purpose })
}

async function adoptTicket(data) {
  if (!alive) return
  ticket.value = data
  savePendingTicket(data)
  drawFailed.value = false
  stage.value = 'waiting'
  scannedBy.value = null
  networkTrouble.value = false
  // 拿到票了，限流倒计时可以收起来（它只管「建不出票」这一段）。
  stopCooldown()
  cooldown.value = 0
  retryAfterCooldown = false
  startTicking()
  await renderQr()
  schedulePoll(0)
}

function confirmPathOf(data) {
  if (data.confirm_path) return data.confirm_path
  return '/qr-confirm?t=' + encodeURIComponent(data.ticket_id) + '&p=' + encodeURIComponent(props.purpose)
}

function cssToken(name, fallback) {
  if (typeof window === 'undefined' || !window.getComputedStyle) return fallback
  const value = window.getComputedStyle(document.documentElement).getPropertyValue(name)
  return (value || '').trim() || fallback
}

/** 二维码的墨色与纸色：令牌层 `--qr-ink` / `--qr-paper`；没定义时返回 null，
 *  调用方就不传 color，让库用默认黑白（库只认 hex，具名色会抛错）。 */
const qrInk = () => toHexColor(cssToken('--qr-ink', ''))
const qrPaper = () => toHexColor(cssToken('--qr-paper', ''))

async function renderQr() {
  if (!canvasRef.value || !ticket.value) return
  const url = qrTargetUrl(config.value, confirmPathOf(ticket.value))
  // 画布按「CSS 尺寸 × 设备像素比」出图：尺寸被窄屏收小之后，仍按物理像素画，
  // 否则小屏上会拿 216px 的位图硬压，扫码时边缘发虚。
  const cssSize = Math.round(canvasRef.value.clientWidth || 0) || 216
  const dpr = window.devicePixelRatio || 1
  const pixels = Math.max(216, Math.round(cssSize * dpr))
  try {
    const ink = qrInk()
    const paper = qrPaper()
    const options = { width: pixels, margin: 1 }
    // 令牌层给了可用的 hex 才指定颜色；否则交给库的默认黑白 —— 传半解析的颜色进去
    // 会让 toCanvas 抛 Invalid hex color，二维码就整块空着（2026-12-10 的空白码）。
    if (ink && paper) options.color = { dark: ink, light: paper }
    await QRCode.toCanvas(canvasRef.value, url, options)
    // qrcode 库会把「CSS 像素尺寸」写成 canvas 的内联 style，内联优先于样式表，
    // 不抹掉它，窄屏上画布就按固有宽度铺出去、把卡片撑破。让它回到样式表的 100%。
    canvasRef.value.style.width = '100%'
    canvasRef.value.style.height = 'auto'
  } catch {
    drawFailed.value = true
    stage.value = 'error'
    errorText.value = '二维码绘制失败，请刷新重试'
  }
}

// ── 倒计时 ──────────────────────────────────────────────────────────────────

function startTicking() {
  stopTicking()
  tick()
  tickTimer = setInterval(tick, 1000)
}

function stopTicking() {
  if (tickTimer) {
    clearInterval(tickTimer)
    tickTimer = null
  }
}

function tick() {
  const expiresAt = Date.parse((ticket.value && ticket.value.expires_at) || '')
  if (!Number.isFinite(expiresAt)) {
    remaining.value = 0
    return
  }
  remaining.value = Math.max(0, Math.round((expiresAt - Date.now()) / 1000))
  // 已扫码就不再按本地时钟判过期：手机一确认，服务端会把领取窗口抬到
  // 「确认后 60 秒」（QR_LOGIN_CLAIM_WINDOW_SECONDS），本地倒计时归零并不代表票死了。
  // 这时候把结论交给轮询 —— 它会回 confirmed / consumed / expired 三者之一。
  if (remaining.value > 0 || stage.value !== 'waiting') return
  markExpired()
}

// ── 轮询 ────────────────────────────────────────────────────────────────────

function schedulePoll(delay = QR_POLL_INTERVAL_MS) {
  stopPolling()
  if (!alive) return
  pollTimer = setTimeout(() => { void pollOnce() }, delay)
}

function stopPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

async function pollOnce() {
  pollTimer = null
  if (!alive) return
  const current = ticket.value
  if (!current) return
  try {
    const data = await pollQrTicket(current.ticket_id, current.claim_secret, remember.value)
    if (!alive) return
    networkTrouble.value = false
    applyStatus(data)
  } catch (err) {
    if (!alive) return
    if (handlePollError(err)) return
    // 网络层失败与 5xx：不判死，隔一拍继续问。断网不等于票没了。
    networkTrouble.value = true
  }
  if (alive && isPending.value) schedulePoll()
}

/** @returns {boolean} true = 已经收尾（不用再排下一次） */
function handlePollError(err) {
  const status = err && err.status
  if (status === 410) {
    markExpired()
    return true
  }
  if (status === 409) {
    markClosed()
    return true
  }
  if (status === 404) {
    // 票不存在（服务端清理过 / claim_secret 不对）。对展示端来说与过期同一种处置。
    markExpired()
    return true
  }
  return false
}

function applyStatus(data) {
  if (!data || drawFailed.value) return
  if (data.expires_at) {
    // 服务端在 confirm 时抬过窗口，本地倒计时跟着走。
    ticket.value = { ...ticket.value, expires_at: data.expires_at }
  }
  if (data.scanned_by && data.scanned_by.name) scannedBy.value = data.scanned_by.name
  if (data.session_issued) {
    finishLoggedIn()
    return
  }
  const status = data.status
  if (status === 'pending') {
    stage.value = 'waiting'
    return
  }
  if (status === 'scanned' || status === 'confirmed') {
    stage.value = 'scanned'
    return
  }
  if (status === 'expired') {
    markExpired()
    return
  }
  if (status === 'cancelled') {
    markCancelled()
    return
  }
  if (status === 'consumed') {
    // 票被领走了，但领的人不是这台电脑（session_issued=false）：被别的窗口 / 别的
    // 设备抢先了，本机没有会话。说清楚，别让人以为登录成功了。
    stage.value = 'error'
    errorText.value = '这张二维码已经在其它设备登录过了，请刷新生成新的'
    clearPendingTicket()
    stopPolling()
  }
}

function finishLoggedIn() {
  clearPendingTicket()
  stopPolling()
  stopTicking()
  stage.value = 'done'
  saveLoginPrefs(props.purpose, { remember: remember.value })
  emit('logged-in')
}

// ── 收尾状态 ────────────────────────────────────────────────────────────────

function markExpired() {
  clearPendingTicket()
  stopPolling()
  if (stage.value !== 'expired') {
    stage.value = 'expired'
    remaining.value = 0
  }
}

function markCancelled() {
  clearPendingTicket()
  stopPolling()
  stage.value = 'cancelled'
}

function markClosed() {
  clearPendingTicket()
  stopPolling()
  stage.value = 'error'
  errorText.value = '这张二维码已经不能再用了，请刷新生成新的'
}

// ── 用户动作 ────────────────────────────────────────────────────────────────

async function refresh() {
  if (busy.value || cooldown.value > 0) return
  busy.value = true
  errorText.value = ''
  networkTrouble.value = false
  const previous = ticket.value
  ticket.value = null
  scannedBy.value = null
  stage.value = 'loading'
  stopPolling()
  stopTicking()
  clearPendingTicket()
  try {
    // **先建新票、成了再作废旧票**：建票失败时（最常见就是限流）手里那张还能接着扫，
    // 不至于「点一下刷新，连唯一的码也弄没了」。两次额度之间重叠几毫秒，可以接受。
    const data = await createQrTicket(props.purpose)
    await adoptTicket({ ...data, purpose: props.purpose })
    if (previous && previous.ticket_id && previous.claim_secret) {
      abortQrTicket(previous.ticket_id, previous.claim_secret).catch(() => {})
    }
  } catch (err) {
    if (!alive) return
    const fallback = previous && ticketStillUsable(previous) ? previous : null
    if (fallback) {
      // 旧码还活着：回到待扫码，只把「这次刷新没成」写在倒计时那行上。
      await adoptTicket(fallback)
      if (err && err.status === 429) startCooldown(err.retryAfter)
      return
    }
    handleCreateFailure(err)
  } finally {
    busy.value = false
  }
}

function ticketStillUsable(data) {
  const expiresAt = Date.parse((data && data.expires_at) || '')
  return Number.isFinite(expiresAt) && expiresAt > Date.now() + 2000
}

/** 建票失败的统一收尾：限流给倒计时并约好到点自动重试，其它错误照旧。 */
function handleCreateFailure(err) {
  stage.value = 'error'
  errorText.value = err && err.message ? err.message : '无法创建二维码'
  if (err && err.status === 429) {
    startCooldown(err.retryAfter, { retry: true })
  }
}

function startCooldown(seconds, { retry = false } = {}) {
  stopCooldown()
  cooldown.value = Math.max(1, Math.ceil(Number(seconds) || 30))
  retryAfterCooldown = Boolean(retry)
  cooldownTimer = setInterval(() => {
    cooldown.value = Math.max(0, cooldown.value - 1)
    if (cooldown.value > 0) return
    stopCooldown()
    if (retryAfterCooldown && alive) {
      retryAfterCooldown = false
      void refresh()
    }
  }, 1000)
}

function stopCooldown() {
  if (cooldownTimer) {
    clearInterval(cooldownTimer)
    cooldownTimer = null
  }
}

async function cancel() {
  if (busy.value) return
  busy.value = true
  const current = ticket.value
  stopPolling()
  stopTicking()
  try {
    if (current && current.ticket_id) {
      await abortQrTicket(current.ticket_id, current.claim_secret)
    }
  } catch (err) {
    // 409 = 手机那边抢先确认了：会话可能已经落在本机，回密码表单会让人以为没登上。
    // 让上层重新查一次会话状态（登录页会自己判已登录并跳走）。
    if (err && err.status === 409) {
      clearPendingTicket()
      busy.value = false
      emit('logged-in')
      return
    }
    // 其它失败（票已经过期 / 网络不通）都不影响"回到密码表单"这一步。
  } finally {
    busy.value = false
  }
  clearPendingTicket()
  emit('close')
}
</script>

<template>
  <div class="qr-panel">
    <div class="qr-box" :class="{ 'is-dim': dimmed }">
      <canvas ref="canvasRef" class="qr-canvas" aria-hidden="true" />
      <div v-if="stage === 'loading'" class="qr-mask">
        <p class="qr-mask-title">正在生成…</p>
      </div>
      <div v-else-if="stage === 'scanned'" class="qr-mask is-scanned">
        <p class="qr-mask-title">已扫码</p>
        <p class="qr-mask-hint">请在手机上确认</p>
      </div>
      <div v-else-if="stage === 'expired'" class="qr-mask">
        <p class="qr-mask-title">二维码已过期</p>
        <p class="qr-mask-hint">点下方「刷新二维码」重新生成</p>
      </div>
      <div v-else-if="stage === 'cancelled'" class="qr-mask">
        <p class="qr-mask-title">已取消</p>
        <p class="qr-mask-hint">刷新后可以重新扫码</p>
      </div>
      <div v-else-if="stage === 'error'" class="qr-mask">
        <p class="qr-mask-title">二维码用不了</p>
        <p class="qr-mask-hint">{{ errorHint }}</p>
      </div>
    </div>

    <p v-if="!isTerminal" class="qr-status" role="status" aria-live="polite">
      {{ statusText }}
    </p>
    <p v-if="stage === 'waiting'" class="qr-countdown">
      有效期剩余 <strong>{{ remaining }}</strong> 秒
    </p>
    <p v-if="cooldown > 0 && !isTerminal" class="qr-cooldown">
      刷新太频繁，当前二维码仍可用；<strong>{{ cooldown }}</strong> 秒后可再刷新
    </p>

    <label class="qr-remember">
      <input v-model="remember" type="checkbox" />
      <span>保持登录</span>
    </label>
    <p class="qr-remember-hint">勾选后本机长期有效；共用电脑请勿勾选。</p>

    <div class="qr-actions">
      <button
        v-if="stage !== 'loading'"
        type="button"
        class="btn btn-block"
        :class="{ 'btn-primary': !isPending && cooldown === 0 }"
        :disabled="busy || cooldown > 0"
        @click="refresh"
      >
        {{ refreshLabel }}
      </button>
      <button
        v-if="isPending"
        type="button"
        class="btn btn-block"
        :disabled="busy"
        @click="cancel"
      >
        取消
      </button>
      <button v-else type="button" class="btn btn-block" @click="emit('close')">
        用密码登录
      </button>
    </div>
  </div>
</template>

<style scoped>
.qr-panel {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}

/* 二维码外面那圈白底：深色卡片上直接贴一张白图会很突兀，套一个圆角纸片。
   尺寸跟着视口收（手机竖屏 375 → 约 202，矮屏再收），桌面封顶 232 —— 手机上
   232 会把卡片撑满、说明文字挤到贴边。 */
.qr-box {
  position: relative;
  width: min(232px, 46vw, 40vh);
  height: auto;
  aspect-ratio: 1 / 1;
  padding: 8px;
  box-sizing: border-box;
  /* 纸色由二维码本身画（canvas 里是 white），这里不再垫底色 —— 深色卡片上
     再套一层白纸会出现两圈白边。 */
  border-radius: 12px;
  /* 这里不能是 grid/flex + 画布 100%：画布的固有尺寸（按 DPR 算出来是 500+px）
     会参与轨道计算，把内容撑到框外面 —— 2026-12-10 手机上就是整块二维码溢出卡片。 */
  display: block;
  transition: filter .2s ease, opacity .2s ease;
}
.qr-box.is-dim {
  filter: grayscale(1);
  opacity: .38;
}

.qr-canvas {
  width: 100%;
  height: auto;
  display: block;
  border-radius: 4px;
}

/* 盖在二维码上的那层说明：它是「这一张现在是什么状态」，不是遮罩动画。 */
.qr-mask {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 16px;
  text-align: center;
  border-radius: 12px;
  background: var(--card);
  color: var(--text);
}
.qr-mask.is-scanned {
  background: var(--card);
}
.qr-mask-title {
  font-size: var(--fs-16);
  font-weight: 700;
}
.qr-mask-hint {
  font-size: var(--fs-12);
  line-height: 1.6;
  color: var(--text-dim);
}

.qr-status {
  min-height: 44px;
  font-size: var(--fs-13);
  line-height: 1.6;
  color: var(--text-dim);
  text-align: center;
}

.qr-countdown {
  font-size: var(--fs-12);
  color: var(--text-dim);
}
.qr-countdown strong {
  color: var(--accent);
  font-variant-numeric: tabular-nums;
}

.qr-cooldown {
  max-width: 100%;
  margin: 0;
  font-size: var(--fs-12);
  line-height: 1.6;
  color: var(--text-dim);
  text-align: center;
}
.qr-cooldown strong {
  color: var(--accent);
  font-variant-numeric: tabular-nums;
}

/* 「保持登录」与密码栏那两行是同一套观感：左对齐、自绘方框、下面一行小字。
   这里没有直接用 LuyunCheckbox —— 它吃的是全局 theme.css 的 --border / --card2，
   登录页是独立的深色页，那两个令牌在这儿没有值，方框在深底上会整个消失。 */
.qr-remember {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  margin: 2px 0 0;
  font-size: var(--fs-13);
  color: var(--text-dim);
  text-align: left;
  cursor: pointer;
}
.qr-remember input[type='checkbox'] {
  appearance: none;
  width: 18px;
  height: 18px;
  margin: 0;
  border: 1.5px solid var(--border);
  border-radius: 5px;
  background: var(--card2);
  cursor: pointer;
  display: inline-grid;
  place-content: center;
  transition: background .12s ease, border-color .12s ease;
}
.qr-remember input[type='checkbox']::after {
  content: '';
  width: 5px;
  height: 9px;
  border: solid currentColor;   /* 勾是画出来的：颜色跟着按钮文字走，别单引令牌 */
  border-width: 0 2px 2px 0;
  transform: rotate(45deg) scale(0);
  transition: transform .12s ease;
}
.qr-remember input[type='checkbox']:checked {
  background: var(--accent);
  border-color: var(--accent);
}
.qr-remember input[type='checkbox']:checked::after {
  transform: rotate(45deg) scale(1);
}
.qr-remember input[type='checkbox']:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.qr-remember-hint {
  width: 100%;
  margin: 0 0 2px;
  font-size: var(--fs-12);
  line-height: 1.5;
  color: var(--text-dim);
  text-align: left;
}

.qr-actions {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 4px;
}


</style>
