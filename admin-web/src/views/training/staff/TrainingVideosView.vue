<script setup>
/** 员工菜品视频库：按菜品找单条教学，页内播放并记录观看。 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { staffRequest } from '../../../utils/hygieneStaff'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import { formatMilliseconds, mergeIntervals, progressLevel } from '../../../utils/trainingFormat'
import { TRAINING_STAFF_HOME_PATH } from '../../../utils/trainingPaths'
import LuyunSelect from '../../../components/ui/LuyunSelect.vue'

useScopedStylesheet('/training.css')

const state = ref('loading')
const errorText = ref('')
const items = ref([])
const options = ref({ stations: [] })
const q = ref('')
const station = ref('')
const selected = ref(null)
const videoEl = ref(null)
const playing = ref(false)
const positionMs = ref(0)
const trackError = ref('')

let sessionId = null
let segments = []
let lastTickMs = null
let flushTimer = null
let searchTimer = null
let pageHideBound = null

const stationChoices = computed(() => [
  { value: '', label: '全部岗位' },
  ...(options.value.stations || []).map((row) => ({ value: row.slug, label: row.title })),
])

const stationMap = computed(() => {
  const map = {}
  for (const row of options.value.stations || []) map[row.slug] = row.title
  return map
})

function coverUrl(item) {
  if (!item?.version?.id || !item.version.cover_rel_path) return ''
  return '/api/teaching/videos/' + item.id + '/cover?v=' + item.version.id
}

function streamUrl(item) {
  if (!item?.version?.id) return ''
  return '/api/teaching/videos/' + item.id + '/stream?v=' + item.version.id
}

function tone(item) {
  const tones = ['is-green', 'is-blue', 'is-rust', 'is-ink', 'is-gold', 'is-teal']
  return tones[(Number(item.id) || 0) % tones.length]
}

function stationsOf(item) {
  return (item.station_slugs || []).map((slug) => stationMap.value[slug] || slug).filter(Boolean)
}

function myLabel(item) {
  if (item.my?.completed) return '已学完'
  if (item.my?.covered_ms > 0) return '看到一半'
  return '还没看'
}

function myClass(item) {
  if (item.my?.completed) return 'is-ok'
  if (item.my?.covered_ms > 0) return 'is-warn'
  return 'is-muted'
}

async function load() {
  state.value = 'loading'
  try {
    const [data, opts] = await Promise.all([
      staffRequest('/api/teaching/videos', { q: q.value.trim() || undefined, station: station.value || undefined }),
      staffRequest('/api/teaching/options').catch(() => ({ stations: [] })),
    ])
    const groups = data.groups || []
    items.value = groups.flatMap((group) => group.items || [])
    options.value = opts
    state.value = 'ready'
  } catch (err) {
    errorText.value = err.message || '视频库加载失败'
    state.value = 'error'
  }
}

function onSearch() {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(load, 280)
}

function pushSegment(a, b) {
  if (!(b > a)) return
  const last = segments[segments.length - 1]
  if (last && a <= last[1] + 400) last[1] = Math.max(last[1], b)
  else segments.push([a, b])
}

async function openVideo(item) {
  if (!item.version || item.version.status !== 'ready') {
    trackError.value = '这条视频还没处理好'
    return
  }
  selected.value = item
  trackError.value = ''
  segments = []
  positionMs.value = 0
  try {
    const started = await staffRequest('/api/teaching/watch/start', {
      method: 'POST',
      body: { video_id: item.id, version_id: item.version.id },
    })
    sessionId = started.session_id
    if (started.position_ms) positionMs.value = started.position_ms
  } catch (err) {
    sessionId = null
    trackError.value = '这次观看不会被记录：' + (err.message || '')
  }
  flushTimer = setInterval(() => { if (playing.value) flush() }, 15000)
}

async function flush() {
  if (!sessionId) return
  const pending = mergeIntervals(segments)
  if (!pending.length) return
  segments = []
  try {
    await staffRequest('/api/teaching/watch/progress', {
      method: 'POST',
      body: { session_id: sessionId, intervals: pending, position_ms: Math.round(positionMs.value) },
    })
  } catch (_err) {
    segments = mergeIntervals([...pending, ...segments])
  }
}

async function endWatch() {
  if (!sessionId) return
  const current = sessionId
  sessionId = null
  const pending = mergeIntervals(segments)
  segments = []
  try {
    await staffRequest('/api/teaching/watch/end', {
      method: 'POST',
      body: { session_id: current, intervals: pending, position_ms: Math.round(positionMs.value) },
    })
  } catch (_err) {
    // ignore
  }
}

async function closeVideo() {
  clearInterval(flushTimer)
  flushTimer = null
  await endWatch()
  selected.value = null
  playing.value = false
}

function onPlay() {
  playing.value = true
  if (videoEl.value) lastTickMs = videoEl.value.currentTime * 1000
}

function onPause() {
  playing.value = false
  lastTickMs = null
  flush()
}

function onSeeking() {
  if (videoEl.value) lastTickMs = videoEl.value.currentTime * 1000
}

function onTimeUpdate() {
  const el = videoEl.value
  if (!el) return
  const at = el.currentTime * 1000
  positionMs.value = at
  if (!el.paused && lastTickMs != null) {
    const delta = at - lastTickMs
    if (delta > 0 && delta <= 2500) pushSegment(lastTickMs, at)
  }
  lastTickMs = at
}

function onEnded() {
  playing.value = false
  flush()
  endWatch()
  const item = selected.value
  if (item) item.my = { ...(item.my || {}), completed: true, covered_ms: item.version.duration_ms || 0 }
}

onMounted(() => {
  load()
  pageHideBound = () => {
    if (!sessionId) return
    const payload = JSON.stringify({
      session_id: sessionId,
      intervals: mergeIntervals(segments),
      position_ms: Math.round(positionMs.value),
    })
    sessionId = null
    navigator.sendBeacon?.('/api/teaching/watch/end', new Blob([payload], { type: 'application/json' }))
  }
  window.addEventListener('pagehide', pageHideBound)
})

onBeforeUnmount(() => {
  clearTimeout(searchTimer)
  clearInterval(flushTimer)
  window.removeEventListener('pagehide', pageHideBound)
  endWatch()
})
</script>

<template>
  <div class="trn-staff-page">
    <RouterLink class="trn-m-back" :to="TRAINING_STAFF_HOME_PATH">← 我的培训</RouterLink>
    <header class="trn-staff-head">
      <p class="trn-staff-kicker">菜品教学</p>
      <h1 class="trn-staff-title">视频库</h1>
      <p class="trn-staff-lead">按菜品找做法，看到九成就记「已学完」。这些是单条教学，不计入课程完成率。</p>
    </header>

    <div class="trn-m-video-filters">
      <input v-model="q" class="trn-input" placeholder="搜菜名或视频标题" @input="onSearch" />
      <LuyunSelect
        v-model="station"
        aria-label="按岗位筛选"
        :options="stationChoices"
        class="trn-m-station-filter"
        @change="load"
      />
    </div>

    <div v-if="state === 'loading'" class="trn-empty">正在加载视频…</div>
    <div v-else-if="state === 'error'" class="trn-empty">{{ errorText }}</div>
    <div v-else-if="!items.length" class="trn-empty">没有找到视频。</div>
    <div v-else class="trn-m-video-grid">
      <button v-for="item in items" :key="item.id" type="button" class="trn-m-video-card" @click="openVideo(item)">
        <span class="trn-m-video-cover" :class="tone(item)">
          <img v-if="coverUrl(item)" :src="coverUrl(item)" alt="" />
          <span class="trn-m-video-cover-title">{{ item.dish_name || item.title }}</span>
          <span class="trn-m-video-dur">{{ formatMilliseconds(item.version?.duration_ms || 0) }}</span>
          <span class="trn-m-video-play">▶</span>
          <span v-if="item.my?.covered_ms" class="trn-m-video-progress"><i :class="'trn-lvl-' + progressLevel((item.my.covered_ms || 0) / (item.version?.duration_ms || 1))" /></span>
        </span>
        <span class="trn-m-video-body">
          <b>{{ item.title }}</b>
          <span class="trn-m-video-meta">{{ stationsOf(item).join(' · ') || item.dish_name }}</span>
          <span class="trn-badge" :class="myClass(item)">{{ myLabel(item) }}</span>
        </span>
      </button>
    </div>

    <div v-if="selected" class="trn-modal-mask" @click.self="closeVideo">
      <div class="trn-modal is-wide">
        <div class="trn-row is-between">
          <b>{{ selected.title }}</b>
          <button type="button" class="trn-btn is-ghost is-sm" @click="closeVideo">关闭</button>
        </div>
        <video
          ref="videoEl"
          class="trn-video"
          :src="streamUrl(selected)"
          :poster="coverUrl(selected) || undefined"
          controls
          playsinline
          preload="metadata"
          @play="onPlay"
          @pause="onPause"
          @seeking="onSeeking"
          @timeupdate="onTimeUpdate"
          @ended="onEnded"
        ></video>
        <p class="trn-faint">{{ selected.dish_name }} · {{ stationsOf(selected).join(' · ') }}</p>
        <p v-if="trackError" class="trn-danger">{{ trackError }}</p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.trn-m-back { display: inline-flex; min-height: 44px; align-items: center; padding: 0 13px; border: 1.4px solid var(--line-control); border-radius: 999px; background: var(--surface-0); color: var(--ink); font-size: var(--fs-12); font-weight: 700; margin-bottom: 10px; }
.trn-m-video-filters { display: flex; gap: 7px; margin: 10px 0 14px; }
.trn-m-video-filters .trn-input { flex: 2; min-width: 0; }
.trn-m-video-filters .trn-m-station-filter { flex: 1; min-width: 0; }
.trn-m-video-grid { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 9px; }
.trn-m-video-card { text-align: left; padding: 0; border: 1.4px solid var(--edge); border-radius: 12px; overflow: hidden; background: var(--surface-0); box-shadow: var(--paper-shadow-sm); color: var(--ink); }
.trn-m-video-cover { position: relative; display: block; aspect-ratio: 16/10; overflow: hidden; }
.trn-m-video-cover img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.trn-m-video-progress { position: absolute; left: 0; right: 0; bottom: 0; height: 3px; }
.trn-m-video-progress i { display: block; height: 100%; background: var(--action); }
.trn-m-video-body { display: block; padding: 7px 9px 9px; }
.trn-m-video-body b { display: block; line-height: 1.4; }
.trn-m-video-meta { display: block; color: var(--ink-faint); margin: 2px 0 4px; }
</style>
