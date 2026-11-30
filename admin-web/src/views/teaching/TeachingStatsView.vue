<script setup>
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '../../api/client'
import LuyunDatePicker from '../../components/ui/LuyunDatePicker.vue'
import { useScopedStylesheet } from '../../composables/useScopedStylesheet'
import {
  formatClock,
  formatDateTime,
  formatPercent,
  formatSpan,
  progressLevel,
  rangePreset,
} from '../../utils/teachingFormat'
import { TEACHING_HOME_PATH, TEACHING_MANAGE_PATH } from '../../utils/teachingPaths'
import { employeeTitle } from '../../utils/employeeTitle'

useScopedStylesheet('/teaching.css')

const activePreset = ref('7d')
const start = ref(rangePreset('7d').start)
const end = ref(rangePreset('7d').end)
const loading = ref(false)
const error = ref('')

const summary = ref(null)
const byVideo = ref([])
const byPeople = ref([])
const tab = ref('video')

const drillVideo = ref(null)
const drillHeat = ref(null)
const drillSessions = ref([])
const drillPerson = ref(null)
const drillLoading = ref(false)

const agenda = computed(() => ({ start: start.value, end: end.value }))

function setPreset(key) {
  activePreset.value = key
  const preset = rangePreset(key)
  start.value = preset.start
  end.value = preset.end
  load()
}

function onCustomDate() {
  activePreset.value = 'custom'
  if (start.value > end.value) {
    const swap = start.value
    start.value = end.value
    end.value = swap
  }
  load()
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const params = { start: start.value, end: end.value }
    const [head, videos, people] = await Promise.all([
      api.get('/api/teaching/admin/stats/summary', params),
      api.get('/api/teaching/admin/stats/videos', params),
      api.get('/api/teaching/admin/stats/people', params),
    ])
    summary.value = head
    byVideo.value = videos.items || []
    byPeople.value = people.items || []
    drillVideo.value = null
    drillPerson.value = null
  } catch (err) {
    error.value = err.message || '统计数据加载失败'
  } finally {
    loading.value = false
  }
}

async function openVideo(row) {
  drillPerson.value = null
  drillVideo.value = row
  drillHeat.value = null
  drillSessions.value = []
  drillLoading.value = true
  try {
    const params = { start: start.value, end: end.value }
    const [heat, sessions] = await Promise.all([
      api.get(`/api/teaching/admin/stats/video/${row.video_id}/heat`, params),
      api.get(`/api/teaching/admin/stats/video/${row.video_id}/sessions`, params),
    ])
    drillHeat.value = heat
    drillSessions.value = sessions.items || []
  } catch (err) {
    error.value = err.message || '下钻失败'
  } finally {
    drillLoading.value = false
  }
}

async function openPerson(row) {
  drillVideo.value = null
  drillPerson.value = null
  drillPerson.value = row
  drillLoading.value = true
  try {
    drillPerson.value = await api.get(`/api/teaching/admin/stats/person/${row.employee_id}`, {
      start: start.value,
      end: end.value,
    })
  } catch (err) {
    error.value = err.message || '下钻失败'
  } finally {
    drillLoading.value = false
  }
}

const dailyMax = computed(() => {
  const rows = summary.value?.daily || []
  return Math.max(1, ...rows.map((row) => Number(row.sessions) || 0))
})

onMounted(() => {
  document.title = '观看数据 · 厨务管家'
  load()
})
</script>

<template>
  <div class="tch-page">
    <header class="tch-head">
      <div class="tch-head-main">
        <p class="tch-kicker">后勤 · 菜品教学</p>
        <h1 class="tch-title">观看数据</h1>
        <p class="tch-lead">次数按「一次播放会话」算，时长按真正看过的片段累加（来回拖不会重复计）。份外人员不计入。</p>
      </div>
      <div class="tch-head-actions">
        <RouterLink class="tch-btn is-sm" :to="TEACHING_HOME_PATH">去列表</RouterLink>
        <RouterLink class="tch-btn is-sm" :to="TEACHING_MANAGE_PATH">视频管理</RouterLink>
      </div>
    </header>

    <div class="tch-toolbar">
      <div class="tch-chiprow">
        <button class="tch-chip" :class="{ 'is-on': activePreset === 'today' }" type="button" @click="setPreset('today')">今天</button>
        <button class="tch-chip" :class="{ 'is-on': activePreset === '7d' }" type="button" @click="setPreset('7d')">近 7 天</button>
        <button class="tch-chip" :class="{ 'is-on': activePreset === '30d' }" type="button" @click="setPreset('30d')">近 30 天</button>
      </div>
      <LuyunDatePicker v-model="start" class="tch-date-picker" aria-label="开始日期" @update:model-value="onCustomDate" />
      <span class="tch-field-hint">至</span>
      <LuyunDatePicker v-model="end" class="tch-date-picker" aria-label="结束日期" @update:model-value="onCustomDate" />
      <span class="tch-field-hint">{{ agenda.start }} ~ {{ agenda.end }}</span>
    </div>

    <p v-if="error" class="tch-error">{{ error }}</p>
    <div v-if="loading" class="tch-empty">正在统计…</div>

    <template v-else-if="summary">
      <div class="tch-stats">
        <div class="tch-stat">
          <div class="tch-stat-label">播放次数</div>
          <div class="tch-stat-num">{{ summary.sessions }}</div>
          <div class="tch-stat-sub">{{ summary.videos }} 条视频被打开过</div>
        </div>
        <div class="tch-stat">
          <div class="tch-stat-label">看过的员工</div>
          <div class="tch-stat-num">{{ summary.viewers }}<span class="tch-stat-sub"> / {{ summary.roster }}</span></div>
          <div class="tch-stat-sub">在册 {{ summary.roster }} 人，其中 {{ summary.viewers }} 人看过</div>
        </div>
        <div class="tch-stat">
          <div class="tch-stat-label">学完的人</div>
          <div class="tch-stat-num">{{ summary.learners }}</div>
          <div class="tch-stat-sub">完播率 {{ formatPercent(summary.completion_rate) }}（学完 ÷ 看过）</div>
        </div>
        <div class="tch-stat">
          <div class="tch-stat-label">累计观看</div>
          <div class="tch-stat-num">{{ formatSpan(summary.covered_ms) }}</div>
          <div class="tch-stat-sub">挂着的时间 {{ formatSpan(summary.wall_seconds * 1000) }}</div>
        </div>
      </div>

      <section v-if="(summary.daily || []).length" class="tch-panel">
        <h2 class="tch-panel-title">每天播放次数</h2>
        <div class="tch-heat is-short">
          <div v-for="row in summary.daily" :key="row.day" class="tch-heat-seg" :title="`${row.day}：${row.sessions} 次`">
            <i :class="`tch-lvl-${row.sessions ? Math.max(1, progressLevel(row.sessions / dailyMax)) : 0}`"></i>
          </div>
        </div>
        <div class="tch-heat-axis">
          <span>{{ summary.daily[0]?.day }}</span>
          <span>{{ summary.daily[summary.daily.length - 1]?.day }}</span>
        </div>
      </section>

      <div class="tch-chiprow is-spaced">
        <button class="tch-chip" :class="{ 'is-on': tab === 'video' }" type="button" @click="tab = 'video'">按视频</button>
        <button class="tch-chip" :class="{ 'is-on': tab === 'people' }" type="button" @click="tab = 'people'">按人</button>
      </div>

      <section v-if="tab === 'video'" class="tch-panel">
        <h2 class="tch-panel-title">每条视频</h2>
        <div v-if="!byVideo.length" class="tch-empty">这段时间还没有人看视频。</div>
        <div v-else class="tch-table-wrap">
          <table class="tch-table">
            <thead>
              <tr>
                <th>视频</th>
                <th class="is-num">看过</th>
                <th class="is-num">次数</th>
                <th class="is-num">已学</th>
                <th class="is-num">完播率</th>
                <th class="is-num">平均覆盖</th>
                <th class="is-num">观看时长</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in byVideo" :key="row.video_id" class="is-clickable" @click="openVideo(row)">
                <td data-label="视频" class="is-strong">
                  {{ row.title }}
                  <div class="tch-field-hint">
                    {{ row.dish_name || '未填菜名' }}
                    <span v-if="row.status === 'archived'"> · 已下架</span>
                    <span v-if="row.version_no"> · 第 {{ row.version_no }} 版</span>
                  </div>
                </td>
                <td data-label="看过" class="is-num">{{ row.viewers }} 人</td>
                <td data-label="次数" class="is-num">{{ row.sessions }}</td>
                <td data-label="已学" class="is-num">{{ row.learners }}</td>
                <td data-label="完播率" class="is-num">{{ formatPercent(row.completion_rate) }}</td>
                <td data-label="平均覆盖" class="is-num">{{ formatPercent(row.avg_covered_rate) }}</td>
                <td data-label="观看时长" class="is-num">{{ formatSpan(row.covered_ms) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-else class="tch-panel">
        <h2 class="tch-panel-title">每位员工</h2>
        <div v-if="!byPeople.length" class="tch-empty">没有在册员工。</div>
        <div v-else class="tch-table-wrap">
          <table class="tch-table">
            <thead>
              <tr>
                <th>员工</th>
                <th class="is-num">视频数</th>
                <th class="is-num">次数</th>
                <th class="is-num">观看时长</th>
                <th class="is-num">已学</th>
                <th class="is-num">还欠</th>
                <th>最近</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in byPeople" :key="row.employee_id" class="is-clickable" @click="openPerson(row)">
                <td data-label="员工" class="is-strong">
                  {{ row.name }}
                  <div class="tch-field-hint">{{ employeeTitle(row) || '未填岗位' }}</div>
                </td>
                <td data-label="视频数" class="is-num">{{ row.videos }}</td>
                <td data-label="次数" class="is-num">{{ row.sessions }}</td>
                <td data-label="观看时长" class="is-num">{{ formatSpan(row.covered_ms) }}</td>
                <td data-label="已学" class="is-num">{{ row.learned }}</td>
                <td data-label="还欠" class="is-num">{{ row.pending }}</td>
                <td data-label="最近">{{ row.last_at ? formatDateTime(row.last_at) : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="drillVideo" class="tch-panel">
        <div class="tch-head">
          <h2 class="tch-panel-title is-tight">{{ drillVideo.title }} · 下钻</h2>
          <button class="tch-btn is-sm" type="button" @click="drillVideo = null">收起</button>
        </div>
        <div v-if="drillLoading" class="tch-empty">正在取明细…</div>
        <template v-else>
          <div v-if="drillHeat">
            <p class="tch-field-hint">哪一段被反复看（20 段，按看过这条视频的人平均）</p>
            <div class="tch-heat">
              <div v-for="seg in drillHeat.segments" :key="seg.index" class="tch-heat-seg" :title="`${formatClock(seg.from_ms)} – ${formatClock(seg.to_ms)}：${formatPercent(seg.ratio)}`">
                <i :class="`tch-lvl-${seg.ratio ? Math.max(1, progressLevel(seg.ratio)) : 0}`"></i>
              </div>
            </div>
            <div class="tch-heat-axis">
              <span>0:00</span>
              <span>{{ formatClock(drillHeat.duration_ms) }}</span>
            </div>
          </div>

          <h3 class="tch-group-title is-spaced">每次观看</h3>
          <div v-if="!drillSessions.length" class="tch-empty">这段时间没有观看记录。</div>
          <div v-else class="tch-table-wrap">
            <table class="tch-table">
              <thead>
                <tr>
                  <th>员工</th>
                  <th>开始</th>
                  <th class="is-num">覆盖</th>
                  <th class="is-num">时长</th>
                  <th class="is-num">挂着</th>
                  <th>结果</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in drillSessions" :key="row.session_id">
                  <td data-label="员工">{{ row.employee_name }}<div class="tch-field-hint">{{ employeeTitle(row) }}</div></td>
                  <td data-label="开始">{{ formatDateTime(row.started_at) }}</td>
                  <td data-label="覆盖" class="is-num">{{ formatPercent(row.coverage) }}</td>
                  <td data-label="时长" class="is-num">{{ formatClock(row.covered_ms) }}</td>
                  <td data-label="挂着" class="is-num">{{ formatClock((row.wall_seconds || 0) * 1000) }}</td>
                  <td data-label="结果">
                    <span class="tch-badge" :class="row.completed ? 'is-learned' : row.coverage > 0 ? 'is-partial' : 'is-muted'">
                      {{ row.completed ? '已学完' : row.coverage > 0 ? '没看完' : '刚打开' }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
      </section>

      <section v-if="drillPerson" class="tch-panel">
        <div class="tch-head">
          <h2 class="tch-panel-title is-tight">{{ drillPerson.name }} · 看过的视频</h2>
          <button class="tch-btn is-sm" type="button" @click="drillPerson = null">收起</button>
        </div>
        <p class="tch-field-hint">{{ employeeTitle(drillPerson) || '未填岗位' }} · 共 {{ drillPerson.sessions }} 次 · {{ formatSpan(drillPerson.covered_ms) }}</p>
        <div v-if="!drillPerson.videos.length" class="tch-empty">这段时间没看过视频。</div>
        <div v-else class="tch-table-wrap">
          <table class="tch-table">
            <thead>
              <tr>
                <th>视频</th>
                <th class="is-num">看几次</th>
                <th class="is-num">覆盖</th>
                <th>状态</th>
                <th>最近</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in drillPerson.videos" :key="row.video_id">
                <td data-label="视频" class="is-strong">{{ row.title }}<div class="tch-field-hint">{{ row.dish_name }}</div></td>
                <td data-label="看几次" class="is-num">{{ row.sessions }}</td>
                <td data-label="覆盖" class="is-num">{{ formatPercent(row.coverage ?? (row.duration_ms ? row.covered_ms / row.duration_ms : 0)) }}</td>
                <td data-label="状态">
                  <span class="tch-badge" :class="row.completed ? 'is-learned' : row.state === 'partial' ? 'is-partial' : 'is-muted'">
                    {{ row.completed ? '已学完' : row.state === 'partial' ? '看了一半' : '还没看' }}
                  </span>
                </td>
                <td data-label="最近">{{ row.last_at ? formatDateTime(row.last_at) : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.tch-toolbar .tch-date-picker { flex: 0 1 150px; width: 150px; }
</style>
