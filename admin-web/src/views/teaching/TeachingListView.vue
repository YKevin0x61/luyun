<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '../../api/client'
import LuyunSelect from '../../components/ui/LuyunSelect.vue'
import { useScopedStylesheet } from '../../composables/useScopedStylesheet'
import { formatClock, progressLevel, watchStateLabel, versionStatusLabel } from '../../utils/teachingFormat'
import {
  TEACHING_HOME_PATH,
  TEACHING_MANAGE_PATH,
  TEACHING_STATS_PATH,
  teachingDetailPath,
} from '../../utils/teachingPaths'

// 公共样式走 public/teaching.css（与播放 / 管理 / 数据 / 我的学习共用一套卡片与徽标）。
useScopedStylesheet('/teaching.css')

const q = ref('')
const station = ref('')
const tag = ref('')
const unlearned = ref(false)
const loading = ref(false)
const error = ref('')
const groups = ref([])
const total = ref(0)
const canManage = ref(false)
const options = ref({ stations: [], tags: [], dishes: [] })
const failedCovers = ref(new Set())

let searchTimer = null
let requestSeq = 0

const stationTitle = computed(() => {
  const map = {}
  for (const row of options.value.stations || []) map[row.slug] = row.title
  return map
})

const activeFilters = computed(
  () => Boolean(q.value.trim() || station.value || tag.value || unlearned.value),
)

const stationChoices = computed(() => [
  { value: '', label: '全部岗位' },
  ...(options.value.stations || []).map((row) => ({ value: row.slug, label: row.title })),
])
const tagChoices = computed(() => [
  { value: '', label: '全部分类' },
  ...(options.value.tags || []).map((row) => ({ value: row, label: row })),
])

function coverUrl(item) {
  const versionId = item?.version?.id
  if (!versionId || !item.version.cover_rel_path) return ''
  return `/api/teaching/videos/${item.id}/cover?v=${versionId}`
}

function markCoverFailed(id) {
  const next = new Set(failedCovers.value)
  next.add(id)
  failedCovers.value = next
}

function initial(item) {
  const text = (item.dish_name || item.title || '菜').trim()
  return text.slice(0, 1)
}

function stationsOf(item) {
  return (item.station_slugs || [])
    .map((slug) => stationTitle.value[slug] || slug)
    .filter(Boolean)
}

function myBadgeClass(item) {
  const state = item?.my?.state
  if (state === 'learned') return 'is-learned'
  if (state === 'partial') return 'is-partial'
  return 'is-muted'
}

function playable(item) {
  return item?.version?.status === 'ready'
}

function detailLink(item) {
  return teachingDetailPath(item.id, canManage.value ? item?.version?.id : null)
}

async function loadOptions() {
  try {
    options.value = await api.get('/api/teaching/options')
  } catch (_err) {
    // 筛选项拿不到不挡列表：搜索与卡片仍然可用。
  }
}

async function loadVideos() {
  const seq = ++requestSeq
  loading.value = true
  error.value = ''
  try {
    const data = await api.get('/api/teaching/videos', {
      q: q.value.trim() || undefined,
      station: station.value || undefined,
      tag: tag.value || undefined,
      unlearned: unlearned.value ? 1 : undefined,
    })
    if (seq !== requestSeq) return
    groups.value = data.groups || []
    total.value = data.total || 0
    canManage.value = Boolean(data.can_manage)
  } catch (err) {
    if (seq !== requestSeq) return
    error.value = err.message || '列表加载失败'
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function onSearchInput() {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(loadVideos, 280)
}

function resetFilters() {
  q.value = ''
  station.value = ''
  tag.value = ''
  unlearned.value = false
  loadVideos()
}

onMounted(() => {
  document.title = '菜品教学 · 厨务管家'
  loadOptions()
  loadVideos()
})

onBeforeUnmount(() => clearTimeout(searchTimer))
</script>

<template>
  <div class="tch-page">
    <header class="tch-head">
      <div class="tch-head-main">
        <p class="tch-kicker">后勤 · 菜品教学</p>
        <h1 class="tch-title">菜品教学</h1>
        <p class="tch-lead">按菜品找做法。看到九成就记「已学完」，下次打开接着上次的位置。</p>
      </div>
      <div v-if="canManage" class="tch-head-actions">
        <RouterLink class="tch-btn is-sm" :to="TEACHING_MANAGE_PATH">视频管理</RouterLink>
        <RouterLink class="tch-btn is-sm" :to="TEACHING_STATS_PATH">观看数据</RouterLink>
      </div>
    </header>

    <div class="tch-toolbar">
      <input
        v-model="q"
        class="tch-input"
        type="search"
        placeholder="搜菜名或视频标题"
        aria-label="搜菜名或视频标题"
        @input="onSearchInput"
      />
      <LuyunSelect
        v-model="station"
        class="tch-filter-select"
        aria-label="按岗位筛选"
        :options="stationChoices"
        @change="loadVideos"
      />
      <LuyunSelect
        v-model="tag"
        class="tch-filter-select"
        aria-label="按分类筛选"
        :options="tagChoices"
        @change="loadVideos"
      />
      <button
        class="tch-chip"
        :class="{ 'is-on': unlearned }"
        type="button"
        @click="unlearned = !unlearned; loadVideos()"
      >
        只看没学的
      </button>
    </div>

    <p v-if="!loading" class="tch-note">
      共 {{ total }} 条<span v-if="activeFilters">（已筛选）</span>
      <button v-if="activeFilters" type="button" class="tch-btn is-ghost is-sm" @click="resetFilters">
        清空筛选
      </button>
    </p>

    <p v-if="error" class="tch-error">{{ error }}</p>

    <div v-if="loading" class="tch-empty">正在加载…</div>

    <template v-else>
      <section v-for="group in groups" :key="group.dish_name || '_'" class="tch-group">
        <div class="tch-group-head">
          <h2 class="tch-group-title">{{ group.dish_name || '还没填菜名' }}</h2>
          <span class="tch-group-count">{{ group.items.length }} 条</span>
        </div>
        <div class="tch-grid">
          <component
            :is="playable(item) ? RouterLink : 'div'"
            v-for="item in group.items"
            :key="item.id"
            class="tch-card"
            :to="playable(item) ? detailLink(item) : undefined"
          >
            <div class="tch-cover">
              <img
                v-if="coverUrl(item) && !failedCovers.has(item.id)"
                :src="coverUrl(item)"
                :alt="item.title"
                loading="lazy"
                @error="markCoverFailed(item.id)"
              />
              <div v-else class="tch-cover-ph" aria-hidden="true">{{ initial(item) }}</div>
              <span v-if="item.version?.duration_ms" class="tch-cover-time">
                {{ formatClock(item.version.duration_ms) }}
              </span>
              <div v-if="item.my?.coverage" class="tch-cover-progress" aria-hidden="true">
                <i :class="`tch-lvl-${progressLevel(item.my?.coverage)}`"></i>
              </div>
            </div>
            <div class="tch-card-body">
              <h3 class="tch-card-title">{{ item.title }}</h3>
              <div class="tch-card-meta">
                <span v-for="name in stationsOf(item)" :key="name" class="tch-tag">{{ name }}</span>
                <span v-for="name in item.tags || []" :key="`t-${name}`" class="tch-tag">{{ name }}</span>
              </div>
              <div class="tch-card-meta">
                <span v-if="item.my" class="tch-badge" :class="myBadgeClass(item)">
                  {{ watchStateLabel(item.my.state) }}
                </span>
                <span v-if="item.status === 'archived'" class="tch-badge is-muted">已下架</span>
                <span v-else-if="!playable(item)" class="tch-badge is-muted">
                  {{ versionStatusLabel(item.version?.status || 'uploading') }}
                  <template v-if="item.version?.status === 'transcoding'"> {{ item.version.progress }}%</template>
                </span>
              </div>
            </div>
          </component>
        </div>
      </section>

      <div v-if="!groups.length" class="tch-empty">
        <template v-if="activeFilters">没有符合条件的视频，换个筛选或清空试试。</template>
        <template v-else-if="canManage">
          还没有教学视频。去
          <RouterLink :to="TEACHING_MANAGE_PATH">视频管理</RouterLink>
          上传第一条。
        </template>
        <template v-else>还没有教学视频，等店长上传后就能在这里看。</template>
      </div>
    </template>
  </div>
</template>

<style scoped>
.tch-note { display: flex; align-items: center; gap: 8px; margin-top: 0; }
.tch-toolbar .tch-filter-select { flex: 0 1 160px; width: 160px; }
</style>
