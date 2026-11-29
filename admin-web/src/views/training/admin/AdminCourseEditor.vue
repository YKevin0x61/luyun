<script setup>
/**
 * 课程编辑器（页内）。保存顺序：先写课程/版本资料（已发布会自动复制出草稿），
 * 拿到草稿版本 id 后再整批保存章节，最后才允许发布。
 */
import { computed, onMounted, ref } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import { CHAPTER_KIND, formatMinutes } from '../../../utils/trainingFormat'
import TrainingIcon from '../components/TrainingIcon.vue'
import LuyunCheckbox from '../../../components/ui/LuyunCheckbox.vue'
import LuyunSelect from '../../../components/ui/LuyunSelect.vue'

const props = defineProps({ courseId: { type: Number, required: true } })
const emit = defineEmits(['back', 'saved'])

const loading = ref(true)
const saving = ref(false)
const publishing = ref(false)
const error = ref('')
const notice = ref('')
const course = ref(null)
const editor = ref(null)
const versions = ref([])
const meta = ref({ stations: [], exams: [], videos: [], courses: [] })
const questions = ref([])
const chapters = ref([])
const tab = ref('chapters')
const coverInput = ref(null)
const richInput = ref(null)
const richTarget = ref(null)

const stations = computed(() => meta.value.stations || [])
const exams = computed(() => meta.value.exams || [])
const videos = computed(() => meta.value.videos || [])
const stationSlugs = computed(() => new Set((editor.value?.stations || []).map((row) => row.station_slug)))
const chapterCount = computed(() => chapters.value.length)
const videoOptions = computed(() => videos.value)
const chapterKindChoices = Object.entries(CHAPTER_KIND).map(([value, label]) => ({ value, label }))
const videoVersionChoices = computed(() => [
  { value: '', label: '选择视频' },
  ...videoOptions.value.map((video) => ({
    value: video.version_id,
    label: video.title + ' · ' + video.dish_name + ' · v' + video.version_no,
  })),
])
const examChoices = computed(() => [
  { value: 0, label: '不绑定考试' },
  ...exams.value.map((exam) => ({ value: exam.id, label: exam.title })),
])
const isPublished = computed(() => editor.value?.status === 'published')

function hydrate(data) {
  course.value = data.course || null
  editor.value = data.editor || null
  versions.value = data.versions || []
  chapters.value = (data.editor?.chapters || []).map((row) => ({
    id: row.id,
    chapter_key: row.chapter_key,
    kind: row.kind,
    title: row.title,
    body_html: row.body_html || '',
    video_id: row.video_id || null,
    video_version_id: row.video_version_id || null,
    quiz_question_ids: [...(row.quiz_question_ids || [])],
    quiz_pass_ratio: row.quiz_pass_ratio ?? 0.8,
    practical_instructions: row.practical_instructions || '',
  }))
  tab.value = 'chapters'
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [data, metaData, questionData] = await Promise.all([
      trainingAdminApi.get('/courses/' + props.courseId),
      trainingAdminApi.get('/meta'),
      trainingAdminApi.get('/questions', { include_inactive: false }),
    ])
    meta.value = metaData
    questions.value = questionData.items || []
    hydrate(data)
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

function addChapter(kind) {
  chapters.value.push({
    chapter_key: '',
    kind,
    title: '',
    body_html: '',
    video_id: null,
    video_version_id: null,
    quiz_question_ids: [],
    quiz_pass_ratio: 0.8,
    practical_instructions: '',
  })
}

function removeChapter(index) {
  chapters.value.splice(index, 1)
}

function moveChapter(index, delta) {
  const next = index + delta
  if (next < 0 || next >= chapters.value.length) return
  const [row] = chapters.value.splice(index, 1)
  chapters.value.splice(next, 0, row)
}

function onVideoChange(row, value) {
  const video = videos.value.find((item) => String(item.version_id) === String(value))
  row.video_id = video ? video.video_id : null
  row.video_version_id = video ? video.version_id : null
}

function toggleQuestion(row, questionId) {
  const ids = row.quiz_question_ids
  const index = ids.indexOf(questionId)
  if (index >= 0) ids.splice(index, 1)
  else ids.push(questionId)
}

function chapterPayload() {
  return chapters.value.map((row) => {
    const base = { chapter_key: row.chapter_key || undefined, kind: row.kind, title: row.title.trim() }
    if (row.kind === 'video') return { ...base, video_id: row.video_id, video_version_id: row.video_version_id }
    if (row.kind === 'richtext') return { ...base, body_html: row.body_html }
    if (row.kind === 'quiz') return { ...base, quiz_question_ids: row.quiz_question_ids, quiz_pass_ratio: Number(row.quiz_pass_ratio) || 0.8 }
    return { ...base, practical_instructions: row.practical_instructions }
  })
}

async function saveMeta() {
  if (!editor.value) return null
  const payload = {
    title: editor.value.title,
    summary: editor.value.summary || '',
    station_slugs: [...stationSlugs.value],
    exam_id: editor.value.exam_id || 0,
    due_days: Number(editor.value.due_days) || 0,
    newcomer_due_days: Number(editor.value.newcomer_due_days) || 0,
    validity_months: Number(editor.value.validity_months) || 0,
    allow_free_order: Boolean(editor.value.allow_free_order),
  }
  const saved = await trainingAdminApi.patch('/courses/' + props.courseId, payload)
  editor.value = saved
  return saved
}

async function save() {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const saved = await saveMeta()
    if (!saved) return
    if (!chapters.value.length) throw new Error('至少要有 1 个章节')
    const savedVersion = await trainingAdminApi.put('/versions/' + saved.id + '/chapters', { chapters: chapterPayload() })
    // 保存接口返回版本详情；用返回值校准 chapter_key 与顺序。
    if (Array.isArray(savedVersion.chapters)) {
      chapters.value = savedVersion.chapters.map((row) => ({
        ...row,
        quiz_question_ids: [...(row.quiz_question_ids || [])],
      }))
    }
    notice.value = '已保存草稿'
    emit('saved')
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    saving.value = false
  }
}

async function publish() {
  publishing.value = true
  error.value = ''
  notice.value = ''
  try {
    await save()
    await trainingAdminApi.post('/versions/' + editor.value.id + '/publish', { require_relearn: false })
    notice.value = '已发布新版本'
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    publishing.value = false
  }
}

async function toggleStation(slug) {
  if (!editor.value) return
  const next = new Set(stationSlugs.value)
  if (next.has(slug)) next.delete(slug)
  else next.add(slug)
  editor.value.stations = [...next].map((value) => ({ station_slug: value, station_title: stations.value.find((s) => s.slug === value)?.title || value }))
}

async function uploadCover(event) {
  const file = event.target.files?.[0]
  if (!file || !editor.value) return
  const form = new FormData()
  form.append('file', file)
  try {
    await trainingAdminApi.upload('/courses/' + props.courseId + '/cover', form)
    notice.value = '封面已更新'
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    event.target.value = ''
  }
}

function pickRichImage(row) {
  richTarget.value = row
  richInput.value?.click()
}

async function uploadRichImage(event) {
  const file = event.target.files?.[0]
  if (!file || !richTarget.value || !editor.value) return
  const form = new FormData()
  form.append('file', file)
  try {
    const result = await trainingAdminApi.upload('/versions/' + editor.value.id + '/richtext', form)
    richTarget.value.body_html = (richTarget.value.body_html || '') + '\n<figure><img src="' + result.url + '" alt=""></figure>\n'
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    event.target.value = ''
  }
}

function coverUrl() {
  return '/api/training/courses/' + props.courseId + '/cover?v=' + (editor.value?.id || '')
}

onMounted(load)
</script>

<template>
  <div v-if="loading" class="trn-empty">正在打开课程…</div>
  <div v-else-if="error && !editor" class="trn-empty">
    {{ error }}
    <button type="button" class="trn-btn is-sm" @click="emit('back')">返回课程库</button>
  </div>
  <div v-else-if="editor" class="trn-stack">
    <div class="trn-row is-between">
      <button type="button" class="trn-link" @click="emit('back')">← 课程库</button>
      <div class="trn-row">
        <button type="button" class="trn-btn" :disabled="saving" @click="save">{{ saving ? '保存中…' : '存草稿' }}</button>
        <button type="button" class="trn-btn is-primary" :disabled="publishing" @click="publish">{{ publishing ? '发布中…' : '发布新版本' }}</button>
      </div>
    </div>

    <div>
      <p class="trn-kicker">课程编辑器 · V{{ editor.version_no }} {{ isPublished ? '已发布' : '草稿' }}</p>
      <h1 class="trn-h1">{{ editor.title }} <span class="trn-badge">{{ isPublished ? '已发布' : '未发布' }}</span></h1>
      <p class="trn-lead">
        {{ chapterCount }} 个章节 · {{ formatMinutes(editor.duration_minutes || 0) }} ·
        {{ editor.stations?.length ? editor.stations.map((s) => s.station_title).join('、') : '尚未指定岗位（按岗位自动报名）' }}
      </p>
    </div>

    <div class="trn-tabs" role="tablist" aria-label="课程编辑栏目">
      <button type="button" class="trn-tab" :class="{ 'is-on': tab === 'chapters' }" @click="tab = 'chapters'">章节内容</button>
      <button type="button" class="trn-tab" :class="{ 'is-on': tab === 'basic' }" @click="tab = 'basic'">基本信息</button>
      <button type="button" class="trn-tab" :class="{ 'is-on': tab === 'publish' }" @click="tab = 'publish'">发布设置</button>
    </div>

    <div v-if="error" class="trn-danger">{{ error }}</div>
    <div v-if="notice" class="trn-link">{{ notice }}</div>

    <template v-if="tab === 'chapters'">
      <div class="trn-editor-grid">
        <section class="trn-card">
          <div class="trn-row is-between">
            <div>
              <h2 class="trn-h3">章节 {{ chapterCount }} 个</h2>
              <p class="trn-muted">默认按顺序解锁；学员完成上一章才能学下一章。</p>
            </div>
            <label class="trn-row trn-muted">
              <LuyunCheckbox
                :model-value="Boolean(editor.allow_free_order)"
                @update:model-value="editor.allow_free_order = $event ? 1 : 0"
              />
              自由顺序
            </label>
          </div>

          <div v-if="!chapters.length" class="trn-empty">还没有章节。用下面的按钮加一个。</div>
          <div v-else class="trn-stack">
            <article v-for="(row, index) in chapters" :key="row.id || index" class="trn-chapter-edit">
              <div class="trn-row is-between">
                <div class="trn-row">
                  <span class="trn-faint">{{ index + 1 }}</span>
                  <LuyunSelect
                    v-model="row.kind"
                    aria-label="章节类型"
                    :options="chapterKindChoices"
                    class="trn-kind-select"
                  />
                  <input v-model="row.title" class="trn-input" maxlength="80" placeholder="章节标题" aria-label="章节标题" />
                </div>
                <div class="trn-row">
                  <button type="button" class="trn-btn is-sm is-ghost" aria-label="上移" @click="moveChapter(index, -1)">↑</button>
                  <button type="button" class="trn-btn is-sm is-ghost" aria-label="下移" @click="moveChapter(index, 1)">↓</button>
                  <button type="button" class="trn-btn is-sm is-ghost trn-danger" aria-label="删除章节" @click="removeChapter(index)"><TrainingIcon name="trash" /></button>
                </div>
              </div>

              <div v-if="row.kind === 'video'" class="trn-field">
                <label>视频版本（只列已转码完成的）</label>
                <LuyunSelect
                  :model-value="row.video_version_id || ''"
                  aria-label="视频版本"
                  :options="videoVersionChoices"
                  @update:model-value="onVideoChange(row, $event)"
                />
                <span v-if="!videoOptions.length" class="trn-faint">视频库里还没有可播版本。</span>
              </div>

              <div v-else-if="row.kind === 'richtext'" class="trn-field">
                <label>正文 HTML</label>
                <textarea v-model="row.body_html" class="trn-textarea" rows="7" placeholder="粘贴或输入正文，可插入图片" />
                <button type="button" class="trn-btn is-sm" @click="pickRichImage(row)">插入图片</button>
              </div>

              <div v-else-if="row.kind === 'quiz'" class="trn-field">
                <label>从题库选题（可多选，至少 {{ Math.ceil((row.quiz_pass_ratio || 0.8) * Math.max(1, row.quiz_question_ids.length)) }} 题答对才通过）</label>
                <div class="trn-question-pick trn-scroll">
                  <label v-for="question in questions" :key="question.id" class="trn-question-line">
                    <LuyunCheckbox
                      :model-value="row.quiz_question_ids.includes(question.id)"
                      @update:model-value="toggleQuestion(row, question.id)"
                    />
                    <span>{{ question.stem }}</span>
                    <em>{{ CHAPTER_KIND[question.kind] || question.kind }}</em>
                  </label>
                </div>
                <label class="trn-row">通过比例
                  <input v-model.number="row.quiz_pass_ratio" class="trn-input trn-ratio-input" type="number" min="0.1" max="1" step="0.05" />
                </label>
              </div>

              <div v-else class="trn-field">
                <label>给学员的实操说明</label>
                <textarea v-model="row.practical_instructions" class="trn-textarea" rows="4" placeholder="拍什么、几张、注意什么" />
              </div>
            </article>
          </div>

          <div class="trn-row trn-add-row">
            <button type="button" class="trn-btn is-sm" @click="addChapter('video')"><TrainingIcon name="video" />视频</button>
            <button type="button" class="trn-btn is-sm" @click="addChapter('richtext')"><TrainingIcon name="file" />图文</button>
            <button type="button" class="trn-btn is-sm" @click="addChapter('quiz')"><TrainingIcon name="help" />测验</button>
            <button type="button" class="trn-btn is-sm" @click="addChapter('practical')"><TrainingIcon name="camera" />实操</button>
          </div>
          <input ref="richInput" type="file" accept="image/*" class="trn-hidden-file" @change="uploadRichImage" />
        </section>

        <aside class="trn-stack">
          <section class="trn-card is-soft">
            <h2 class="trn-h3">发布前检查</h2>
            <ul class="trn-check-list">
              <li><TrainingIcon name="check" />至少 1 个章节</li>
              <li><TrainingIcon name="check" />视频章节选的都是已转码版本</li>
              <li><TrainingIcon name="check" />测验题足够且启用</li>
              <li><TrainingIcon name="check" />结业考试已发布、题量够</li>
              <li><TrainingIcon name="check" />岗位至少选一个（或允许全员）</li>
            </ul>
          </section>
        </aside>
      </div>
    </template>

    <template v-else-if="tab === 'basic'">
      <div class="trn-editor-grid">
        <section class="trn-card trn-stack">
          <label class="trn-field"><span>课程名称</span>
            <input v-model="editor.title" class="trn-input" maxlength="80" />
          </label>
          <label class="trn-field"><span>简介</span>
            <textarea v-model="editor.summary" class="trn-textarea" rows="4" maxlength="500" />
          </label>
          <div class="trn-field">
            <span>培训岗位（发布后按岗位自动报名）</span>
            <div class="trn-chiprow">
              <button
                v-for="station in stations"
                :key="station.slug"
                type="button"
                class="trn-chip"
                :class="{ 'is-on': stationSlugs.has(station.slug) }"
                @click="toggleStation(station.slug)"
              >{{ station.title }}</button>
            </div>
          </div>
        </section>
        <aside class="trn-stack">
          <section class="trn-card">
            <h2 class="trn-h3">课程封面</h2>
            <img class="trn-video-cover" :src="coverUrl()" alt="课程封面" />
            <button type="button" class="trn-btn is-block" @click="coverInput?.click()">更换封面</button>
            <input ref="coverInput" type="file" accept="image/*" class="trn-hidden-file" @change="uploadCover" />
            <p class="trn-faint">建议 16:9，自动裁切。</p>
          </section>
        </aside>
      </div>
    </template>

    <template v-else>
      <div class="trn-editor-grid">
        <section class="trn-card trn-stack">
          <label class="trn-field"><span>结业考试</span>
            <LuyunSelect
              :model-value="editor.exam_id ?? 0"
              aria-label="结业考试"
              :options="examChoices"
              @update:model-value="editor.exam_id = $event"
            />
          </label>
          <div class="trn-grid-3">
            <label class="trn-field"><span>报名后几天截止</span>
              <input v-model.number="editor.due_days" class="trn-input" type="number" min="0" />
            </label>
            <label class="trn-field"><span>新人几天截止</span>
              <input v-model.number="editor.newcomer_due_days" class="trn-input" type="number" min="0" />
            </label>
            <label class="trn-field"><span>有效期（月）</span>
              <input v-model.number="editor.validity_months" class="trn-input" type="number" min="0" />
            </label>
          </div>
          <p class="trn-faint">0 表示不设。有效期到后需要重学，旧记录保留。</p>
        </section>
        <aside class="trn-card is-soft">
          <h2 class="trn-h3">版本</h2>
          <p class="trn-muted">发布后版本冻结；再改内容会自动复制出新草稿。</p>
          <div class="trn-stack">
            <div v-for="version in versions" :key="version.id" class="trn-row is-between">
              <span>v{{ version.version_no }} · {{ version.status === 'published' ? '已发布' : '草稿' }}</span>
              <span class="trn-faint">{{ version.published_at ? version.published_at.slice(0, 10) : '' }}</span>
            </div>
          </div>
        </aside>
      </div>
    </template>
  </div>
</template>

<style scoped>
.trn-h3 { font-family: var(--font-display); font-size: var(--fs-20); font-weight: 800; margin: 0 0 2px; }
.trn-chapter-edit { border: 1.4px solid var(--line-control); border-radius: 12px; padding: 10px; background: var(--surface-1); display: grid; gap: 8px; }
.trn-kind-select { width: 92px; }
.trn-chapter-edit .trn-input { flex: 1; min-width: 120px; }
.trn-question-pick { max-height: 220px; overflow-y: auto; border: 1px solid var(--line); border-radius: 10px; padding: 6px 8px; }
.trn-question-line { display: flex; gap: 7px; align-items: flex-start; padding: 5px 0; font-size: var(--fs-12); border-bottom: 1px dashed var(--line); }
.trn-question-line:last-child { border-bottom: 0; }
.trn-question-line span { flex: 1; }
.trn-question-line em { font-style: normal; font-size: var(--fs-12); color: var(--ink-faint); flex: none; }
.trn-ratio-input { width: 80px; }
.trn-add-row { margin-top: 10px; }
.trn-hidden-file { display: none; }
.trn-check-list { list-style: none; padding: 0; margin: 8px 0 0; display: grid; gap: 7px; font-size: var(--fs-12); color: var(--ink-dim); }
.trn-check-list li { display: flex; gap: 6px; align-items: center; }
.trn-chiprow { display: flex; flex-wrap: wrap; gap: 6px; }
</style>
