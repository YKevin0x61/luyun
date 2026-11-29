<script setup>
/** 员工章节学习：视频 / 图文 / 章节测验 / 实操四种内容。 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { staffRequest } from '../../../utils/hygieneStaff'
import { useScopedStylesheet } from '../../../composables/useScopedStylesheet'
import { trainingStaffApi, errorMessage } from '../../../utils/trainingApi'
import { CHAPTER_KIND, PRACTICAL_STATUS, formatMilliseconds, mergeIntervals, optionLetter, progressLevel } from '../../../utils/trainingFormat'
import {
  TRAINING_STAFF_HOME_PATH,
  trainingStaffChapterPath, trainingStaffCoursePath,
} from '../../../utils/trainingPaths'

useScopedStylesheet('/training.css')

const route = useRoute()
const router = useRouter()
const courseId = computed(() => Number(route.query.id || 0))
const chapterId = computed(() => Number(route.query.chapter || 0))

const state = ref('loading')
const errorText = ref('')
const data = ref(null)
const course = ref(null)

const answers = reactive({})
const quizResult = ref(null)
const quizError = ref('')
const quizBusy = ref(false)
const readBusy = ref(false)

// 实操视频没有业务体积上限，默认 120 秒只够传照片；带视频时放宽到 6 小时。
const VIDEO_UPLOAD_TIMEOUT_MS = 6 * 60 * 60 * 1000
const practicalPhotos = ref([])
const practicalVideo = ref(null)
const practicalNote = ref('')
const practicalBusy = ref(false)
const practicalError = ref('')
const uploadPercent = ref(0)

const videoEl = ref(null)
const stageEl = ref(null)
const speed = ref(1)
const playing = ref(false)
const positionMs = ref(0)
const hint = ref('')
const trackingError = ref('')
const videoCompleted = ref(false)
const refreshed = ref(false)

let sessionId = null
let trackEnabled = false
let segments = []
let lastTickMs = null
let flushTimer = null
let pageHideBound = null
let refreshTimer = null

const chapter = computed(() => data.value?.chapter || null)
const progress = computed(() => data.value?.progress || {})
const video = computed(() => data.value?.video || null)
const questions = computed(() => data.value?.questions || [])
const submissions = computed(() => data.value?.submissions || [])
const isCompleted = computed(() => progress.value.status === 'completed' || videoCompleted.value)
const streamUrl = computed(() => video.value?.stream_url || '')
const coverUrl = computed(() => video.value?.cover_url || '')
const durationMs = computed(() => Number(video.value?.duration_ms) || 0)

const siblings = computed(() => course.value?.chapters || [])
const siblingIndex = computed(() => siblings.value.findIndex((row) => row.id === chapterId.value))
const prevChapter = computed(() => (siblingIndex.value > 0 ? siblings.value[siblingIndex.value - 1] : null))
const nextChapter = computed(() => {
  const index = siblingIndex.value
  if (index < 0 || index >= siblings.value.length - 1) return null
  return siblings.value[index + 1]
})

const kindLabel = computed(() => CHAPTER_KIND[chapter.value?.kind] || '章节')

function pushSegment(a, b) {
  if (!(b > a)) return
  const last = segments[segments.length - 1]
  if (last && a <= last[1] + 400) last[1] = Math.max(last[1], b)
  else {
    segments.push([a, b])
    if (segments.length > 240) segments = mergeIntervals(segments)
  }
}

function onLoadedMetadata() {
  if (videoEl.value) videoEl.value.playbackRate = speed.value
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
  if (videoEl.value) lastTickMs = videoEl.value.currentTime * 1000
}

function onTimeUpdate() {
  const el = videoEl.value
  if (!el) return
  const now = el.currentTime * 1000
  positionMs.value = now
  if (!el.paused && lastTickMs != null) {
    const delta = now - lastTickMs
    if (delta > 0 && delta <= 2500) pushSegment(lastTickMs, now)
  }
  lastTickMs = now
}

function onEnded() {
  playing.value = false
  flushProgress()
  endWatch()
  refreshTimer = setTimeout(refreshCourseProgress, 1200)
}

function changeSpeed(value) {
  speed.value = value
  if (videoEl.value) videoEl.value.playbackRate = value
}

function togglePlay() {
  const el = videoEl.value
  if (!el) return
  if (el.paused) el.play().catch(() => {})
  else el.pause()
}

function seekTo(event) {
  const el = videoEl.value
  if (!el) return
  const value = Number(event.target.value) || 0
  el.currentTime = value / 1000
  positionMs.value = value
}

async function toggleFullscreen() {
  const el = stageEl.value
  const node = videoEl.value
  if (document.fullscreenElement) {
    await document.exitFullscreen?.()
    return
  }
  if (el?.requestFullscreen) await el.requestFullscreen()
  else if (node?.webkitEnterFullscreen) node.webkitEnterFullscreen()
  else if (node?.requestFullscreen) await node.requestFullscreen()
}

async function flushProgress() {
  if (!sessionId || !trackEnabled) return
  const pending = mergeIntervals(segments)
  if (!pending.length) return
  segments = []
  try {
    await staffRequest('/api/teaching/watch/progress', {
      method: 'POST',
      body: { session_id: sessionId, intervals: pending, position_ms: Math.round(positionMs.value) },
    })
  } catch (err) {
    segments = mergeIntervals([...pending, ...segments])
    trackingError.value = errorMessage(err)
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
    // 关闭页面时失败就交给下次续播。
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
    navigator.sendBeacon?.('/api/teaching/watch/end', new Blob([payload], { type: 'application/json' }))
  } catch (_err) {
    // ignore
  }
}

async function startWatch() {
  if (!video.value) return
  try {
    const started = await staffRequest('/api/teaching/watch/start', {
      method: 'POST',
      body: { video_id: video.value.video_id, version_id: video.value.version_id },
    })
    sessionId = started.session_id
    trackEnabled = true
    hint.value = started.resume ? '接着上次看到的位置' : ''
  } catch (err) {
    trackEnabled = false
    trackingError.value = '这次观看不会被记录：' + errorMessage(err)
  }
}

async function refreshCourseProgress() {
  if (!courseId.value) return
  try {
    const next = await trainingStaffApi.get('/courses/' + courseId.value)
    course.value = next
    const row = (next.chapters || []).find((item) => item.id === chapterId.value)
    if (row?.progress?.status === 'completed') {
      videoCompleted.value = true
      if (!refreshed.value) {
        refreshed.value = true
        hint.value = '这一节已记入学完 ✅'
      }
    }
  } catch (_err) {
    // 进度刷新失败不挡学习。
  }
}

function chooseAnswer(questionId, index) {
  const current = answers[questionId] || []
  const question = questions.value.find((row) => row.id === questionId)
  if (question?.kind === 'multiple') {
    answers[questionId] = current.includes(index) ? current.filter((item) => item !== index) : [...current, index]
  } else {
    answers[questionId] = [index]
  }
}

function isChosen(questionId, index) {
  return (answers[questionId] || []).includes(index)
}

async function submitQuiz() {
  quizError.value = ''
  quizBusy.value = true
  try {
    const payload = {}
    for (const question of questions.value) payload[String(question.id)] = answers[question.id] || []
    quizResult.value = await trainingStaffApi.post('/chapters/' + chapterId.value + '/quiz', { answers: payload })
    await refreshCourseProgress()
  } catch (err) {
    quizError.value = errorMessage(err)
  } finally {
    quizBusy.value = false
  }
}

async function markRead() {
  readBusy.value = true
  try {
    data.value = await trainingStaffApi.post('/chapters/' + chapterId.value + '/read', {})
    await refreshCourseProgress()
  } catch (err) {
    errorText.value = errorMessage(err)
  } finally {
    readBusy.value = false
  }
}

function onPhotos(event) {
  practicalPhotos.value = Array.from(event.target.files || []).slice(0, 6)
}

function onVideo(event) {
  practicalVideo.value = event.target.files?.[0] || null
}

async function submitPractical() {
  practicalError.value = ''
  if (!practicalPhotos.value.length && !practicalVideo.value) {
    practicalError.value = '至少交一张照片或一段视频'
    return
  }
  practicalBusy.value = true
  uploadPercent.value = 0
  try {
    const form = new FormData()
    for (const file of practicalPhotos.value) form.append('photos', file)
    if (practicalVideo.value) form.append('video', practicalVideo.value)
    form.append('note', practicalNote.value)
    data.value = await trainingStaffApi.upload('/chapters/' + chapterId.value + '/practical', form, (event) => {
      uploadPercent.value = event.percent || 0
    }, { timeoutMs: practicalVideo.value ? VIDEO_UPLOAD_TIMEOUT_MS : undefined })
    practicalPhotos.value = []
    practicalVideo.value = null
    practicalNote.value = ''
    await refreshCourseProgress()
  } catch (err) {
    practicalError.value = errorMessage(err)
  } finally {
    practicalBusy.value = false
  }
}

function goChapter(row) {
  if (!row || row.locked) return
  router.push(trainingStaffChapterPath(courseId.value, row.id))
}

onMounted(async () => {
  if (!chapterId.value) { state.value = 'error'; errorText.value = '缺少章节编号'; return }
  try {
    const [detail, courseDetail] = await Promise.all([
      trainingStaffApi.get('/chapters/' + chapterId.value),
      courseId.value ? trainingStaffApi.get('/courses/' + courseId.value) : Promise.resolve(null),
    ])
    data.value = detail
    course.value = courseDetail
    videoCompleted.value = detail.progress?.status === 'completed'
    if (detail.chapter?.kind === 'video') await startWatch()
    state.value = 'ready'
  } catch (err) {
    errorText.value = errorMessage(err)
    state.value = 'error'
  }
  flushTimer = setInterval(() => { if (playing.value) flushProgress() }, 15000)
  pageHideBound = () => { flushProgress(); sendBeaconEnd() }
  window.addEventListener('pagehide', pageHideBound)
})

onBeforeUnmount(() => {
  clearInterval(flushTimer)
  clearTimeout(refreshTimer)
  window.removeEventListener('pagehide', pageHideBound)
  endWatch()
})
</script>

<template>
  <div class="trn-staff-page trn-chapter-page">
    <div class="trn-m-chapter-bar">
      <RouterLink class="trn-m-back" :to="courseId ? trainingStaffCoursePath(courseId) : TRAINING_STAFF_HOME_PATH">← {{ course?.title || '课程' }}</RouterLink>
      <span class="trn-m-chapter-pos">第 {{ (siblingIndex ?? -1) + 1 }} / {{ siblings.length }} 章</span>
    </div>

    <div v-if="state === 'loading'" class="trn-empty">正在打开这一节…</div>
    <div v-else-if="state === 'error'" class="trn-empty">{{ errorText }}</div>

    <template v-else-if="chapter">
      <div v-if="chapter.kind === 'video'" ref="stageEl" class="trn-m-video-stage">
        <video
          v-if="streamUrl"
          ref="videoEl"
          class="trn-m-video"
          :src="streamUrl"
          :poster="coverUrl || undefined"
          playsinline
          preload="metadata"
          @loadedmetadata="onLoadedMetadata"
          @play="onPlay"
          @pause="onPause"
          @seeking="onSeeking"
          @timeupdate="onTimeUpdate"
          @ended="onEnded"
          @click="togglePlay"
        ></video>
        <button v-if="streamUrl && !playing" type="button" class="trn-m-video-play" aria-label="播放" @click.stop="togglePlay">▶</button>
        <div v-if="!streamUrl" class="trn-empty">这一节的视频还没准备好。</div>
      </div>

      <div v-if="chapter.kind === 'video'" class="trn-m-video-tools">
        <div class="trn-m-video-row">
          <button type="button" class="trn-speed-btn is-play" @click="togglePlay">{{ playing ? '暂停' : '播放' }}</button>
          <input class="trn-m-seek" type="range" min="0" :max="durationMs || 0" step="100" :value="positionMs" aria-label="播放进度" @input="seekTo" />
          <span class="trn-m-video-clock">{{ formatMilliseconds(positionMs) }} / {{ formatMilliseconds(durationMs) }}</span>
        </div>
        <div class="trn-m-video-row is-end">
          <span class="trn-m-video-label">倍速</span>
          <button v-for="value in [0.75, 1, 1.25, 1.5]" :key="value" type="button" class="trn-speed-btn" :class="{ 'is-on': speed === value }" @click="changeSpeed(value)">{{ value }}×</button>
          <button type="button" class="trn-speed-btn is-ghost" @click="toggleFullscreen">全屏</button>
        </div>
      </div>

      <div class="trn-chapter-head">
        <span class="trn-badge" :class="isCompleted ? 'is-ok' : 'is-warn'">{{ isCompleted ? '已学完' : kindLabel }}</span>
        <h1 class="trn-staff-title">{{ chapter.title }}</h1>
        <p class="trn-staff-lead">{{ data.course?.title }}</p>
      </div>
      <p v-if="hint" class="trn-m-watch-hint">{{ hint }}</p>
      <p v-if="trackingError" class="trn-m-watch-hint is-warn">{{ trackingError }}</p>

      <section v-if="chapter.kind === 'richtext'" class="trn-html trn-chapter-body" v-html="chapter.body_html || ''"></section>

      <section v-if="chapter.kind === 'quiz'" class="trn-chapter-body">
        <p v-if="quizResult" class="trn-m-quiz-score">得分 {{ quizResult.score }} / {{ quizResult.total }}（{{ Math.round((quizResult.pass_ratio || 0) * 100) }}% 通过）</p>
        <div v-for="(question, index) in questions" :key="question.id" class="trn-question">
          <div class="trn-question-head"><b>{{ index + 1 }}. {{ question.stem }}</b><span>{{ question.kind === 'multiple' ? '多选' : '单选' }}</span></div>
          <button
            v-for="(option, optionIndex) in question.options"
            :key="optionIndex"
            type="button"
            class="trn-option"
            :class="{ 'is-on': isChosen(question.id, optionIndex) }"
            @click="chooseAnswer(question.id, optionIndex)"
          >
            <span class="trn-answer-dot">{{ optionLetter(optionIndex) }}</span>{{ option }}
          </button>
          <div v-if="quizResult" class="trn-quiz-result">
            <p v-for="row in quizResult.items.filter((item) => item.question_id === question.id)" :key="row.question_id">
              <span :class="row.passed ? 'trn-ok' : 'trn-danger'">{{ row.passed ? '答对了' : '答错了' }}</span>
              <span class="trn-faint">正确答案：{{ (row.correct || []).map(optionLetter).join('、') }}</span>
            </p>
          </div>
        </div>
        <p v-if="quizError" class="trn-danger">{{ quizError }}</p>
        <button type="button" class="trn-btn is-primary is-block" :disabled="quizBusy" @click="submitQuiz">{{ quizBusy ? '判分中…' : quizResult ? '再答一次' : '提交答案' }}</button>
      </section>

      <section v-if="chapter.kind === 'practical'" class="trn-chapter-body">
        <p class="trn-chapter-note">{{ chapter.practical_instructions }}</p>
        <div v-for="submission in submissions" :key="submission.id" class="trn-m-submission">
          <div class="trn-row is-between">
            <b>第 {{ submission.attempt_no }} 次提交</b>
            <span class="trn-badge" :class="submission.status === 'approved' ? 'is-ok' : submission.status === 'rejected' ? 'is-danger' : 'is-warn'">{{ PRACTICAL_STATUS[submission.status] || submission.status }}</span>
          </div>
          <p v-if="submission.reject_reason" class="trn-danger">{{ submission.reject_reason }}</p>
          <p v-if="submission.video_status === 'transcoding'" class="trn-faint">视频还在转码，转完才能审。</p>
        </div>
        <div class="trn-m-upload-card">
          <div class="trn-field">
            <span>照片（最多 6 张）</span>
            <input id="trn-practical-photos" class="trn-file-hidden" type="file" accept="image/*" multiple @change="onPhotos" />
            <label for="trn-practical-photos" class="trn-btn is-block trn-file-pick">选择照片…</label>
          </div>
          <div class="trn-field">
            <span>或者一段视频（≤10 分钟）</span>
            <input id="trn-practical-video" class="trn-file-hidden" type="file" accept="video/*" @change="onVideo" />
            <label for="trn-practical-video" class="trn-btn is-block trn-file-pick">选择视频…</label>
          </div>
          <label class="trn-field"><span>说明（可选）</span><textarea v-model="practicalNote" rows="3" placeholder="哪一步不确定，或者想补充什么"></textarea></label>
          <div v-if="practicalBusy" class="trn-progress"><i :class="'trn-lvl-' + progressLevel(uploadPercent / 100)" /></div>
          <p v-if="practicalError" class="trn-danger">{{ practicalError }}</p>
          <button type="button" class="trn-btn is-primary is-block" :disabled="practicalBusy" @click="submitPractical">{{ practicalBusy ? '上传中 ' + uploadPercent + '%' : '提交实操' }}</button>
        </div>
      </section>

      <button v-if="chapter.kind === 'richtext' && !isCompleted" type="button" class="trn-btn is-primary is-block trn-m-read" :disabled="readBusy" @click="markRead">{{ readBusy ? '记录中…' : '我已读完这一节' }}</button>

      <div class="trn-m-chapter-nav">
        <button type="button" class="trn-m-navbtn" :class="{ 'is-disabled': !prevChapter }" :disabled="!prevChapter" @click="goChapter(prevChapter)">上一节</button>
        <button type="button" class="trn-m-navbtn is-primary" :class="{ 'is-disabled': !nextChapter }" :disabled="!nextChapter" @click="goChapter(nextChapter)">
          {{ nextChapter ? '下一章：' + nextChapter.title : '已是最后一章' }}
        </button>
      </div>
      <p class="trn-faint trn-m-chapter-foot">视频来回拖不会重复计时；看完这一节会自动记入学时。</p>
    </template>
    <RouterLink v-else class="trn-m-back" :to="TRAINING_STAFF_HOME_PATH">回我的培训</RouterLink>
  </div>
</template>

<style scoped>
.trn-m-chapter-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.trn-m-back { display: inline-flex; min-height: 44px; align-items: center; padding: 0 13px; border: 1.4px solid var(--line-control); border-radius: 999px; background: var(--surface-0); color: var(--ink); font-size: var(--fs-12); font-weight: 700; }
.trn-m-chapter-pos { font-size: var(--fs-12); color: var(--ink-faint); }
.trn-m-video-stage { position: relative; margin: 0 -16px;  aspect-ratio: 16/9; }
.trn-m-video { width: 100%; height: 100%; object-fit: contain; }
.trn-m-video-play { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); width: 56px; height: 56px; border-radius: 50%; border: 2px solid var(--on-ink); background: color-mix(in srgb, var(--ink) 66%, transparent); color: var(--surface-0); font-size: var(--fs-20); padding-left: 4px; }
/* 播放进度条（2026-11-30）：accent-color 只换颜色，滑块还是系统样式；这里
   关掉原生外观，轨道与圆点自己画，键盘与无障碍语义仍由 input[type=range] 提供。 */
.trn-m-seek {
  flex: 1;
  min-width: 100px;
  appearance: none;
  height: 16px;
  background: transparent;
  cursor: pointer;
}
.trn-m-seek::-webkit-slider-runnable-track {
  height: 6px;
  border-radius: var(--r-full);
  background: var(--surface-2);
  border: 1px solid var(--edge);
}
.trn-m-seek::-webkit-slider-thumb {
  appearance: none;
  width: 14px;
  height: 14px;
  margin-top: -5px;
  border-radius: 50%;
  background: var(--action);
  border: 2px solid var(--edge);
}
.trn-m-seek::-moz-range-track {
  height: 6px;
  border-radius: var(--r-full);
  background: var(--surface-2);
  border: 1px solid var(--edge);
}
.trn-m-seek::-moz-range-thumb {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: var(--action);
  border: 2px solid var(--edge);
}
.trn-m-seek:focus-visible { outline: 3px solid var(--focus-ring); outline-offset: 2px; }
.trn-file-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
  border: 0;
}
.trn-file-pick { margin-top: 6px; }
.trn-chapter-head { padding-top: 16px; }
.trn-chapter-head .trn-staff-title { font-size: var(--fs-24); margin: 6px 0 3px; }
.trn-m-video-tools { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; padding: 10px 11px; border: 1.4px solid var(--line-control); border-radius: 12px; background: var(--surface-0); }
.trn-m-video-row { display: flex; align-items: center; gap: 8px; }
.trn-m-video-row.is-end { justify-content: flex-end; }
.trn-m-video-row .trn-speed-btn { min-height: 44px; padding: 0 11px; }
.trn-m-video-clock { flex: none; font-size: var(--fs-11); color: var(--ink-dim); font-variant-numeric: tabular-nums; }
.trn-m-video-label { margin-right: auto; font-size: var(--fs-11); color: var(--ink-faint); }
.trn-m-watch-hint { border-left: 3px solid var(--ok); background: var(--surface-2); border-radius: 8px; padding: 7px 9px; font-size: var(--fs-12); color: var(--ink-dim); margin: 8px 0; }
.trn-m-watch-hint.is-warn { border-left-color: var(--danger-bright); }
.trn-chapter-body { margin-top: 14px; }
.trn-m-quiz-score { font-weight: 700; color: var(--ok); }
.trn-quiz-result { margin-top: 6px; font-size: var(--fs-12); display: flex; flex-direction: column; gap: 2px; }
.trn-m-submission { border: 1.3px solid var(--line-control); border-radius: 10px; padding: 8px 10px; margin-bottom: 7px; }
.trn-m-submission p { margin: 5px 0 0; font-size: var(--fs-12); }
.trn-m-upload-card { border: 1.4px dashed var(--line-control); border-radius: 12px; padding: 10px; margin-top: 10px; background: var(--surface-0); }
.trn-m-read { margin-top: 14px; }
.trn-m-chapter-nav { display: flex; gap: 8px; margin-top: 18px; }
.trn-m-navbtn { flex: 1; min-height: 44px; border: 1.4px solid var(--line-control); border-radius: 10px; background: var(--surface-0); font-size: var(--fs-12); font-weight: 700; color: var(--ink); }
.trn-m-navbtn.is-primary { background: var(--action); color: var(--action-ink); }
.trn-m-navbtn.is-disabled { opacity: .5; }
.trn-m-chapter-foot { font-size: var(--fs-12); margin-top: 10px; }
.trn-ok { color: var(--ok); font-weight: 700; }
.trn-field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 9px; font-size: var(--fs-12); }
.trn-field input, .trn-field textarea { border: 1.3px solid var(--line-control); border-radius: 8px; padding: 8px; background: var(--surface-0); font: inherit; }
.trn-speed-btn { min-height: 44px; padding: 0 10px; border: 1.3px solid var(--line-control); border-radius: 999px; background: var(--surface-0); font-size: var(--fs-12); }
.trn-speed-btn.is-on { background: var(--ink); color: var(--on-ink); }
.trn-speed-btn.is-play { min-width: 54px; background: var(--action); border-color: var(--edge); color: var(--on-ink); font-weight: 700; }
.trn-faint { color: var(--ink-faint); font-size: var(--fs-12); }
.trn-danger { color: var(--danger-bright); font-size: var(--fs-12); }
.trn-question-head { display: flex; justify-content: space-between; font-size: var(--fs-12); }
</style>
