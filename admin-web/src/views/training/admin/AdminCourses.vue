<script setup>
/** 课程库：列表 + 新建；点编辑打开页内课程编辑器。 */
import { computed, onMounted, ref, watch } from 'vue'
import { trainingAdminApi, errorMessage } from '../../../utils/trainingApi'
import { formatMinutes, progressLevel } from '../../../utils/trainingFormat'
import TrainingIcon from '../components/TrainingIcon.vue'
import AdminCourseEditor from './AdminCourseEditor.vue'
import LuyunSelect from '../../../components/ui/LuyunSelect.vue'

const emit = defineEmits(['navigate'])

const loading = ref(true)
const error = ref('')
const courses = ref([])
const meta = ref({ stations: [] })
const keyword = ref('')
const station = ref('')
const status = ref('all')
const stationChoices = computed(() => [
  { value: '', label: '全部岗位' },
  ...(meta.value.stations || []).map((item) => ({ value: item.slug, label: item.title })),
])
const statusChoices = [
  { value: 'all', label: '全部状态' },
  { value: 'published', label: '已发布' },
  { value: 'draft', label: '草稿' },
  { value: 'archived', label: '已下架' },
]
const createOpen = ref(false)
const createForm = ref({ title: '', summary: '' })
const creating = ref(false)
const editingId = ref(0)
let timer = null

const filtered = computed(() => {
  if (status.value === 'all') return courses.value
  return courses.value.filter((course) => course.status === status.value)
})
const coverTone = (id) => ['is-green', 'is-rust', 'is-blue', 'is-teal', 'is-gold', 'is-ink'][Number(id) % 6]
const statusText = (course) => (course.status === 'archived' ? '已下架' : course.status === 'draft' ? '草稿' : '已发布')

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [list, metaData] = await Promise.all([
      trainingAdminApi.get('/courses', { q: keyword.value || undefined, station: station.value || undefined }),
      trainingAdminApi.get('/meta'),
    ])
    courses.value = list.items || []
    meta.value = metaData
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

watch(keyword, () => {
  clearTimeout(timer)
  timer = setTimeout(load, 300)
})
watch(station, load)

async function createCourse() {
  if (!createForm.value.title.trim()) {
    error.value = '课程名称不能为空'
    return
  }
  creating.value = true
  error.value = ''
  try {
    const version = await trainingAdminApi.post('/courses', {
      title: createForm.value.title.trim(),
      summary: createForm.value.summary.trim(),
    })
    createOpen.value = false
    createForm.value = { title: '', summary: '' }
    editingId.value = version.course_id
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    creating.value = false
  }
}

async function archive(course) {
  if (!window.confirm(course.status === 'archived' ? '恢复这门课程？' : '下架这门课程？已报名的人仍可继续学。')) return
  try {
    await trainingAdminApi.post('/courses/' + course.id + (course.status === 'archived' ? '/restore' : '/archive'), {})
    await load()
  } catch (err) {
    error.value = errorMessage(err)
  }
}

onMounted(load)
</script>

<template>
  <AdminCourseEditor
    v-if="editingId"
    :course-id="editingId"
    @back="editingId = 0; load()"
    @saved="load"
  />
  <div v-else class="trn-stack">
    <div class="trn-toolbar">
      <label class="trn-search">
        <TrainingIcon name="search" class="icon" />
        <input v-model="keyword" type="search" placeholder="搜课程名、标签" aria-label="搜课程" />
      </label>
      <LuyunSelect
        v-model="station"
        aria-label="按岗位筛选"
        :options="stationChoices"
        class="trn-toolbar-filter"
      />
      <LuyunSelect
        v-model="status"
        aria-label="按状态筛选"
        :options="statusChoices"
        class="trn-toolbar-filter"
      />
      <span class="trn-faint">共 {{ filtered.length }} 门</span>
      <button type="button" class="trn-btn is-primary" @click="createOpen = true"><TrainingIcon name="plus" />新建课程</button>
    </div>

    <div v-if="loading" class="trn-empty">正在加载课程库…</div>
    <div v-else-if="error" class="trn-empty">
      {{ error }}
      <button type="button" class="trn-btn is-sm" @click="load">重试</button>
    </div>
    <div v-else-if="!filtered.length" class="trn-empty">
      还没有课程。点上方「新建课程」开始。
    </div>
    <div v-else class="trn-course-grid">
      <article v-for="course in filtered" :key="course.id" class="trn-course">
        <div class="trn-cover" :class="coverTone(course.id)">
          <img v-if="course.cover_url" class="trn-cover-img" :src="course.cover_url" :alt="course.title" />
          <div class="trn-cover-inner">
            <span class="trn-cover-kicker">{{ course.station_titles?.length ? course.station_titles.join(' · ') : '全员' }}</span>
            <h2 class="trn-cover-title">{{ course.title }}</h2>
            <p class="trn-cover-sub">{{ course.summary || '还没有写简介。' }}</p>
            <div class="trn-cover-foot">
              <span>{{ course.chapter_count || 0 }} 章 · {{ formatMinutes(course.duration_minutes) }}</span>
              <span>v{{ course.version_no || 1 }}</span>
            </div>
          </div>
          <div class="trn-cover-status"><span class="trn-badge">{{ statusText(course) }}</span></div>
        </div>
        <div class="trn-course-body">
          <h3 class="trn-course-title">{{ course.title }}</h3>
          <div class="trn-course-meta">
            <span>{{ course.active_enrollments || 0 }} 人在学</span>
            <span>{{ course.completed_enrollments || 0 }} 人完成</span>
            <span>{{ course.due_days ? course.due_days + ' 天截止' : '不设截止' }}</span>
          </div>
          <div class="trn-course-stat">
            <div class="trn-progress"><i :class="'trn-lvl-' + progressLevel((course.completed_enrollments || 0) / Math.max(1, (course.active_enrollments || 0) + (course.completed_enrollments || 0)))" /></div>
            <span>{{ Math.round(((course.completed_enrollments || 0) * 100) / Math.max(1, (course.active_enrollments || 0) + (course.completed_enrollments || 0))) }}%</span>
          </div>
          <div class="trn-course-actions">
            <button type="button" class="trn-btn" @click="editingId = course.id">编辑</button>
            <button type="button" class="trn-btn" @click="archive(course)">{{ course.status === 'archived' ? '恢复' : '下架' }}</button>
          </div>
        </div>
      </article>
    </div>

    <div v-if="createOpen" class="trn-modal-mask" @click.self="createOpen = false">
      <div class="trn-modal" role="dialog" aria-label="新建课程">
        <h2 class="trn-h1">新建课程</h2>
        <p class="trn-lead">先建一个空壳，再进编辑器加章节、设岗位与考试。</p>
        <div class="trn-stack">
          <label class="trn-field"><span>课程名称</span>
            <input v-model="createForm.title" class="trn-input" maxlength="80" placeholder="如：食品安全与卫生规范" />
          </label>
          <label class="trn-field"><span>简介</span>
            <textarea v-model="createForm.summary" class="trn-textarea" rows="4" maxlength="500" placeholder="员工在课程详情页看到的说明" />
          </label>
          <div v-if="error" class="trn-danger">{{ error }}</div>
          <div class="trn-actions">
            <button type="button" class="trn-btn" @click="createOpen = false">取消</button>
            <button type="button" class="trn-btn is-primary" :disabled="creating" @click="createCourse">{{ creating ? '创建中…' : '创建并编辑' }}</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 工具栏最后一项：桌面靠右；窄屏换行后也贴右边界，不在左边孤零零一块。 */
.trn-toolbar .trn-btn { margin-left: auto; }
.trn-toolbar .trn-toolbar-filter { width: auto; min-width: 130px; }
</style>
