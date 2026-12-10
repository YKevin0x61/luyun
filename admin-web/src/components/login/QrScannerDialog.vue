<script setup>
// 手机端「扫一扫」（ADR 0173 的补充）：用手机摄像头扫电脑上的登录二维码。
//
// 两条路：
//  - 实时取景：getUserMedia + jsQR 逐帧解码。浏览器只在 HTTPS / localhost 下给摄像头，
//    局域网 http://IP 联调时这条必然失败，不是代码错；
//  - 拍照识别：<input capture> 调系统相机拍一张再本地解码，HTTP 环境也能用。
// 解码成功后只认本站 /qr-confirm 链接（utils/qrScan.js），其余一律提示重扫。
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import jsQR from 'jsqr'
import { parseConfirmTarget } from '../../utils/qrScan'

const emit = defineEmits(['close'])
const router = useRouter()

const videoEl = ref(null)
const fileEl = ref(null)
const cameraReady = ref(false)
const cameraUnavailable = ref(false)
const hint = ref('')
const errorText = ref('')
const scanning = ref(true)

const DECODE_INTERVAL_MS = 120
const REJECT_REPEAT_MS = 2000

let stream = null
let rafId = 0
let lastDecodeAt = 0
let lastRejectText = ''
let lastRejectAt = 0
let closed = false
let canvasEl = null

const origin = typeof window !== 'undefined' ? window.location.origin : ''

const tip = computed(() =>
  cameraReady.value
    ? '把电脑屏幕上的二维码放进取景框，识别后自动跳到确认页'
    : '摄像头打不开时，可以直接拍一张电脑上的二维码',
)

onMounted(() => {
  document.body.style.overflow = 'hidden'
  window.addEventListener('keydown', onKeydown)
  void startCamera()
})

onBeforeUnmount(() => {
  closed = true
  stopCamera()
  document.body.style.overflow = ''
  window.removeEventListener('keydown', onKeydown)
})

function onKeydown(event) {
  if (event.key === 'Escape') close()
}

async function startCamera() {
  const hasCamera = typeof navigator !== 'undefined'
    && navigator.mediaDevices
    && typeof navigator.mediaDevices.getUserMedia === 'function'
  if (!hasCamera) {
    cameraUnavailable.value = true
    hint.value = '当前浏览器不允许网页直接调摄像头（需要 HTTPS），请用下面的拍照识别。'
    return
  }
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: 'environment' } },
      audio: false,
    })
    if (closed) {
      stopCamera()
      return
    }
    const video = videoEl.value
    if (!video) {
      stopCamera()
      return
    }
    video.srcObject = stream
    await video.play().catch(() => {})
    cameraReady.value = true
    hint.value = ''
    tick()
  } catch (err) {
    cameraUnavailable.value = true
    hint.value = err && err.name === 'NotAllowedError'
      ? '摄像头权限被拒绝。可在浏览器设置里允许，或直接用下面的拍照识别。'
      : '摄像头打不开（这台设备可能没有可用的后置摄像头），请用下面的拍照识别。'
  }
}

function stopCamera() {
  if (rafId) {
    cancelAnimationFrame(rafId)
    rafId = 0
  }
  if (stream) {
    stream.getTracks().forEach((track) => track.stop())
    stream = null
  }
  if (videoEl.value) videoEl.value.srcObject = null
  cameraReady.value = false
}

function tick() {
  if (closed || !scanning.value) return
  rafId = requestAnimationFrame(() => {
    const now = performance.now()
    if (now - lastDecodeAt >= DECODE_INTERVAL_MS) {
      lastDecodeAt = now
      decodeVideoFrame()
    }
    tick()
  })
}

function decodeVideoFrame() {
  const video = videoEl.value
  if (!video || !video.videoWidth || video.readyState < 2) return
  const result = decodeImage(video, video.videoWidth, video.videoHeight, 640)
  if (result) handleCode(result)
}

/** 把任意图像源画进离屏 canvas 再交给 jsQR（长边封顶，手机上别按 4K 逐帧解）。 */
function decodeImage(source, width, height, maxSide) {
  if (!canvasEl) canvasEl = document.createElement('canvas')
  const scale = Math.min(1, maxSide / Math.max(width, height))
  const w = Math.max(1, Math.round(width * scale))
  const h = Math.max(1, Math.round(height * scale))
  canvasEl.width = w
  canvasEl.height = h
  const ctx = canvasEl.getContext('2d', { willReadFrequently: true })
  if (!ctx) return null
  ctx.drawImage(source, 0, 0, w, h)
  const image = ctx.getImageData(0, 0, w, h)
  const code = jsQR(image.data, image.width, image.height, { inversionAttempts: 'dontInvert' })
  return code && code.data ? code.data : null
}

async function handleCode(text) {
  if (!scanning.value) return
  const target = parseConfirmTarget(text, origin)
  if (!target) {
    rejectCode(text)
    return
  }
  scanning.value = false
  stopCamera()
  try {
    await router.push(target)
    close()
  } catch {
    scanning.value = true
    errorText.value = '打开确认页失败，请重试'
    void startCamera()
  }
}

function rejectCode(text) {
  const now = performance.now()
  // 同一张非法码会被逐帧重复解出来：冷却后仍要提示，但别每 120ms 闪一次。
  if (text === lastRejectText && now - lastRejectAt < REJECT_REPEAT_MS) return
  lastRejectText = text
  lastRejectAt = now
  errorText.value = '不是本系统的登录二维码，请对准电脑屏幕上的二维码'
}

async function onFileChange(event) {
  const file = event.target.files && event.target.files[0]
  // 允许重复选同一张：不清空的话第二次 change 不触发。
  event.target.value = ''
  if (!file) return
  errorText.value = ''
  const url = URL.createObjectURL(file)
  try {
    const img = new Image()
    img.src = url
    await img.decode()
    const text = decodeImage(img, img.naturalWidth, img.naturalHeight, 1200)
    if (!text) {
      errorText.value = '这张照片里没识别出二维码，请重拍一张'
      return
    }
    await handleCode(text)
  } catch {
    errorText.value = '照片读取失败，请重试'
  } finally {
    URL.revokeObjectURL(url)
  }
}

function close() {
  if (closed) return
  closed = true
  stopCamera()
  document.body.style.overflow = ''
  emit('close')
}
</script>

<template>
  <div class="qs" role="dialog" aria-modal="true" aria-label="扫一扫">
    <div class="qs-card">
      <header class="qs-head">
        <p class="qs-title">扫一扫</p>
        <button type="button" class="qs-close" aria-label="关闭扫一扫" @click="close">
          <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
            <path d="M6 6l12 12M18 6L6 18" />
          </svg>
        </button>
      </header>

      <div class="qs-stage" :class="{ 'is-idle': !cameraReady }">
        <video ref="videoEl" class="qs-video" playsinline muted aria-hidden="true" />
        <div v-if="cameraReady" class="qs-frame" aria-hidden="true">
          <span class="qs-corner tl"></span>
          <span class="qs-corner tr"></span>
          <span class="qs-corner bl"></span>
          <span class="qs-corner br"></span>
        </div>
        <p v-if="hint" class="qs-hint">{{ hint }}</p>
      </div>

      <p class="qs-tip">{{ tip }}</p>
      <p v-if="errorText" class="qs-error" role="alert">{{ errorText }}</p>

      <label v-if="!cameraReady" class="qs-photo">
        <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
          <path d="M4 8.5A2.5 2.5 0 0 1 6.5 6h1.2l1-1.6h4.6L14.3 6h3.2A2.5 2.5 0 0 1 20 8.5v8A2.5 2.5 0 0 1 17.5 19h-11A2.5 2.5 0 0 1 4 16.5Z" />
          <circle cx="12" cy="12.5" r="3.2" />
        </svg>
        <span>拍一张二维码照片</span>
        <input ref="fileEl" type="file" accept="image/*" capture="environment" @change="onFileChange" />
      </label>
    </div>
  </div>
</template>

<style scoped>
.qs {
  position: fixed;
  inset: 0;
  z-index: var(--z-queue);
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 16px;
  background: color-mix(in srgb, var(--bg) 82%, transparent);
}

.qs-card {
  width: min(440px, 100%);
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  border: 1px solid var(--border);
  border-radius: 16px;
  background: var(--card);
  color: var(--text);
}

.qs-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.qs-title {
  margin: 0;
  font-size: var(--fs-16);
  font-weight: 700;
}

.qs-close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  margin: -8px -8px -8px 0;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: var(--text-dim);
  cursor: pointer;
}
.qs-close:hover { color: var(--text); }

.qs-stage {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  aspect-ratio: 1 / 1;
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card2);
}

.qs-video {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.qs-stage.is-idle .qs-video { display: none; }

.qs-frame {
  position: absolute;
  inset: 14%;
  pointer-events: none;
}

.qs-corner {
  position: absolute;
  width: 26px;
  height: 26px;
  border: 3px solid var(--accent);
  border-radius: 4px;
}
.qs-corner.tl { top: 0; left: 0; border-right: 0; border-bottom: 0; }
.qs-corner.tr { top: 0; right: 0; border-left: 0; border-bottom: 0; }
.qs-corner.bl { bottom: 0; left: 0; border-right: 0; border-top: 0; }
.qs-corner.br { bottom: 0; right: 0; border-left: 0; border-top: 0; }

.qs-hint {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  margin: 0;
  padding: 24px;
  color: var(--text-dim);
  font-size: var(--fs-13);
  line-height: 1.7;
  text-align: center;
}

.qs-tip {
  margin: 0;
  color: var(--text-dim);
  font-size: var(--fs-12);
  line-height: 1.6;
  text-align: center;
}

.qs-error {
  margin: 0;
  color: var(--red);
  font-size: var(--fs-13);
  line-height: 1.6;
  text-align: center;
}

.qs-photo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 44px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--card2);
  color: var(--text);
  font-size: var(--fs-13);
  cursor: pointer;
}
.qs-photo:hover { border-color: var(--accent); }
.qs-photo input { display: none; }
</style>
