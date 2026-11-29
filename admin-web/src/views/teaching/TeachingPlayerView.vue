<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { api } from '../../api/client'
import { useScopedStylesheet } from '../../composables/useScopedStylesheet'
import { formatClock, formatPercent, mergeIntervals, watchStateLabel } from '../../utils/teachingFormat'
import { TEACHING_HOME_PATH, teachingDetailPath } from '../../utils/teachingPaths'

// 播放页是沉浸页（页面清单里 flush + ownBottomBar）：不叠工作台底栏，内容自己铺满。
useScopedStylesheet('/teaching.css')

const route = useRoute()
const videoId = computed(() => Number(route.query.id) || 0)
const requestedVersionId = computed(() => Number(route.query.v) || 0)

const loading = ref(true)
const error = ref('')
const video = ref(null)
const my = ref(null)
const canManage = ref(false)
const version = ref(null)
const siblings = ref([])
const stationMap = ref({})

const stageEl = ref(null)
const videoEl = ref(null)
const playing = ref(false)
const positionMs = ref(0)
const speed = ref(1)
const hint = ref('')
const trackingError = ref('')

const SPEEDS = [0.75, 1, 1.25, 1.5]

let sessionId = null
let trackEnabled = false
let segments = []
let lastTickMs = null
let lastFlushAt = 0
let flushTimer = null
let completedNotified = false
let pendingSeekMs = 0
let pageHideBound = null

const durationMs = computed(() => Number(version.value?.duration_ms) || 0)
const coverUrl = computed(() => {
  if (!video.value?.id || !version.value?.id || !version.value?.cover_rel_path) return ''
  return `/api/teaching/videos/${video.value.id}/cover?v=${version.value.id}`
})
const streamUrl = computed(() => {
  if (!video.value?.id || !version.value?.id) return ''
  return `/api/teaching/videos/${video.value.id}/stream?v=${version.value.id}`
})
const canPlay = computed(() => version.value?.status === 'ready' && Boolean(streamUrl.value))
// my 是**视频级**累计（详情 / watch/start / watch/progress 三处给的都是同一形状）：
// 单次会话从 0 起，绝不能拿会话的 covered_ms 覆盖它，否则「已学完」会被刷回「还没看」。
const coveredMs = computed(() => {
  const duration = durationMs.value
  const value = Math.max(0, Number(my.value?.covered_ms) || 0)
  return duration > 0 ? Math.min(duration, value) : value
})
const completed = computed(() => Boolean(my.value?.completed))
const watchState = computed(() => {
  if (completed.value) return 'learned'
  return my.value?.state || 'untouched'
})
const coveragePercent = computed(() => {
  if (!durationMs.value) return 0
  return Math.min(100, Math.round((coveredMs.value / durationMs.value) * 100))
})
const stationTitle = computed(() => {
  const slugs = video.value?.station_slugs || []
  return slugs.map((slug) => stationMap.value[slug] || slug).join(' · ')
})

function pushSegment(a, b) {
  if (!(b > a)) return
  const last = segments[segments.length - 1]
  if (last && a <= last[1] + 400) {
    last[1] = Math.max(last[1], b)
  } else {
    segments.push([a, b])
    if (segments.length > 240) segments = mergeIntervals(segments)
  }
}

function onLoadedMetadata() {
  const el = videoEl.value
  if (!el) return
  if (pendingSeekMs > 1000 && pendingSeekMs < (el.duration * 1000 || durationMs.value) - 3000) {
    el.currentTime = pendingSeekMs / 1000
    hint.value = `接着上次看到的 ${formatClock(pendingSeekMs)} 继续`
  }
  pendingSeekMs = 0
  el.playbackRate = speed.value
}

function onPlay() {
  playing.value = true
  if (videoEl.value) lastTickMs = videoEl.value.currentTime * 1000
}

function onPause() {
  playing.value = false
  lastTickMs = null
  flushProgress()
}

function onSeeking() {
  // 拖动进度条不是「看了中间那一段」——只更新游标，不记区间。
  if (videoEl.value) lastTickMs = videoEl.value.currentTime * 1000
}

function onTimeUpdate() {
  const el = videoEl.value
  if (!el) return
  const now = el.currentTime * 1000
  positionMs.value = now
  if (!el.paused && lastTickMs != null) {
    const delta = now - lastTickMs
    // 单次跳动超过 2.5 秒当成跳转（网络缓冲也会跳，宁可少记不多记）。
    if (delta > 0 && delta <= 2500) pushSegment(lastTickMs, now)
  }
  lastTickMs = now
}

function onEnded() {
  playing.value = false
  flushProgress()
  endWatch()
}

function changeSpeed(value) {
  speed.value = value
  if (videoEl.value) videoEl.value.playbackRate = value
}

async function toggleFullscreen() {
  const el = stageEl.value
  const videoNode = videoEl.value
  if (document.fullscreenElement) {
    await document.exitFullscreen?.()
    return
  }
  if (el?.requestFullscreen) {
    await el.requestFullscreen()
  } else if (videoNode?.webkitEnterFullscreen) {
    // iOS Safari 只允许 video 元素自己进全屏。
    videoNode.webkitEnterFullscreen()
  } else if (videoNode?.requestFullscreen) {
    await videoNode.requestFullscreen()
  }
}

async function flushProgress() {
  if (!sessionId || !trackEnabled) return
  const pending = mergeIntervals(segments)
  if (!pending.length) return
  segments = []
  try {
    const res = await api.post('/api/teaching/watch/progress', {
      session_id: sessionId,
      intervals: pending,
      position_ms: Math.round(positionMs.value),
    })
    if (res.my) my.value = res.my
    if (completed.value && !completedNotified) {
      completedNotified = true
      hint.value = '这条已经学完，记在「已学完」里了 ✅'
    }
  } catch (err) {
    // 进度上报失败不挡播放；把没送出去的段放回去，下一次 15 秒再报一次。
    segments = mergeIntervals([...pending, ...segments])
    trackingError.value = err.message || '观看进度没能保存'
  }
}

async function endWatch() {
  if (!sessionId) return
  const current = sessionId
  sessionId = null
  const pending = mergeIntervals(segments)
  segments = []
  try {
    await api.post('/api/teaching/watch/end', {
      session_id: current,
      intervals: pending,
      position_ms: Math.round(positionMs.value),
    })
  } catch (_err) {
    // 关页时保存失败无可挽回，服务端的 30 分钟续播会兜住下一次。
  }
}

function sendBeaconEnd() {
  if (!sessionId) return
  const payload = JSON.stringify({
    session_id: sessionId,
    intervals: mergeIntervals(segments),
    position_ms: Math.round(positionMs.value),
  })
  sessionId = null
  segments = []
  try {
    navigator.sendBeacon?.(
      '/api/teaching/watch/end',
      new Blob([payload], { type: 'application/json' }),
    )
  } catch (_err) {
    // ignore
  }
}

async function load() {
  if (!videoId.value) {
    error.value = '缺少视频编号'
    loading.value = false
    return
  }
  loading.value = true
  try {
    const data = await api.get(`/api/teaching/videos/${videoId.value}`)
    video.value = data.video
    my.value = data.my
    canManage.value = Boolean(data.can_manage)
    const versions = data.video?.versions || []
    const current = versions.find((row) => row.id === data.video?.current_version_id) || null
    const picked =
      canManage.value && requestedVersionId.value
        ? versions.find((row) => row.id === requestedVersionId.value)
        : null
    version.value = picked || current
    document.title = `${data.video?.title || '看视频'} · 厨务管家`
    await Promise.all([loadStationNames(), startWatch()])
    await loadSiblings()
  } catch (err) {
    error.value = err.message || '视频加载失败'
  } finally {
    loading.value = false
  }
}

async function loadStationNames() {
  try {
    const options = await api.get('/api/teaching/options')
    const map = {}
    for (const row of options.stations || []) map[row.slug] = row.title
    stationMap.value = map
  } catch (_err) {
    stationMap.value = {}
  }
}

async function startWatch() {
  if (canManage.value) {
    // 管理端预览不落观看行（服务端也会 403）；不拦播放，只说明一句。
    hint.value = '管理端预览不计入员工观看数据'
    return
  }
  try {
    const started = await api.post('/api/teaching/watch/start', { video_id: videoId.value })
    sessionId = started.session_id
    trackEnabled = true
    pendingSeekMs = Number(started.position_ms) || 0
    if (started.my) my.value = started.my
    if (started.resume) hint.value = '接着上次看'
    if (completed.value) hint.value = '这条已经学完了，再看一遍不重复计数'
  } catch (err) {
    // 员工会话过期 / 管理端 cookie 混用时这里会失败；播放仍继续，只是不记数据。
    trackEnabled = false
    trackingError.value = err.message || '这次观看不会被记录'
  }
}

async function loadSiblings() {
  try {
    const data = await api.get('/api/teaching/videos')
    const dish = video.value?.dish_name || ''
    siblings.value = (data.items || [])
      .filter((row) => row.id !== videoId.value)
      .filter((row) => (dish ? row.dish_name === dish : true))
      .slice(0, 6)
  } catch (_err) {
    siblings.value = []
  }
}

onMounted(() => {
  load()
  flushTimer = setInterval(() => {
    if (playing.value) flushProgress()
  }, 15000)
  pageHideBound = () => {
    flushProgress()
    sendBeaconEnd()
  }
  window.addEventListener('pagehide', pageHideBound)
})

onBeforeUnmount(() => {
  clearInterval(flushTimer)
  window.removeEventListener('pagehide', pageHideBound)
  endWatch()
})
</script>

<template>
  <div class="tch-player">
    <header class="tch-player-head">
      <RouterLink class="tch-btn is-ghost is-sm" :to="TEACHING_HOME_PATH">← 全部菜品</RouterLink>
    </header>

    <div v-if="loading" class="tch-empty">正在打开视频…</div>
    <div v-else-if="error" class="tch-empty">
      <p>{{ error }}</p>
      <RouterLink class="tch-btn is-sm" :to="TEACHING_HOME_PATH">回列表</RouterLink>
    </div>

    <template v-else>
      <h1 class="tch-player-title">{{ video.title }}</h1>
      <p class="tch-player-sub">
        <span v-if="video.dish_name">{{ video.dish_name }}</span>
        <span v-if="stationTitle"> · {{ stationTitle }}</span>
        <span v-if="version"> · 第 {{ version.version_no }} 版</span>
      </p>

      <div ref="stageEl" class="tch-stage">
        <video
          v-if="canPlay"
          ref="videoEl"
          class="tch-video"
          :src="streamUrl"
          :poster="coverUrl || undefined"
          controls
          playsinline
          preload="metadata"
          @loadedmetadata="onLoadedMetadata"
          @play="onPlay"
          @pause="onPause"
          @seeking="onSeeking"
          @timeupdate="onTimeUpdate"
          @ended="onEnded"
        ></video>
        <div v-else class="tch-stage-note">
          <template v-if="version?.status === 'transcoding'">视频正在转码（{{ version.progress }}%），转完这里就能看。</template>
          <template v-else-if="version?.status === 'failed'">这次上传转码失败，请让店长在「视频管理」里重试或换一个文件。</template>
          <template v-else-if="version?.status === 'file_removed'">这个版本的文件已经清掉了。</template>
          <template v-else>这条视频还没有可播放的文件。</template>
        </div>
      </div>

      <div class="tch-controls">
        <div class="tch-speed" role="group" aria-label="播放速度">
          <button
            v-for="value in SPEEDS"
            :key="value"
            type="button"
            class="tch-chip"
            :class="{ 'is-on': speed === value }"
            :aria-pressed="speed === value"
            @click="changeSpeed(value)"
          >
            {{ value }}×
          </button>
        </div>
        <button type="button" class="tch-btn is-sm" @click="toggleFullscreen">全屏</button>
        <span class="tch-progress-readout">
          已看 {{ coveragePercent }}%
          <template v-if="durationMs"> · 共 {{ formatClock(durationMs) }}</template>
        </span>
        <span v-if="my" class="tch-badge" :class="completed ? 'is-learned' : coveredMs ? 'is-partial' : 'is-muted'">
          {{ watchStateLabel(watchState) }}
        </span>
      </div>

      <p v-if="hint" class="tch-hint">{{ hint }}</p>
      <p v-if="trackingError" class="tch-error">{{ trackingError }}</p>

      <p v-if="video.summary" class="tch-note">{{ video.summary }}</p>

      <section v-if="siblings.length" class="tch-siblings">
        <h2 class="tch-group-title">这道菜的其它做法</h2>
        <div class="tch-grid">
          <RouterLink
            v-for="row in siblings"
            :key="row.id"
            class="tch-card"
            :to="teachingDetailPath(row.id, canManage ? row.version?.id : null)"
          >
            <div class="tch-cover">
              <img
                v-if="row.version?.cover_rel_path"
                :src="`/api/teaching/videos/${row.id}/cover?v=${row.version.id}`"
                :alt="row.title"
                loading="lazy"
              />
              <div v-else class="tch-cover-ph" aria-hidden="true">{{ (row.dish_name || row.title).slice(0, 1) }}</div>
              <span v-if="row.version?.duration_ms" class="tch-cover-time">{{ formatClock(row.version.duration_ms) }}</span>
            </div>
            <div class="tch-card-body">
              <h3 class="tch-card-title">{{ row.title }}</h3>
            </div>
          </RouterLink>
        </div>
      </section>
    </template>
  </div>
</template>
