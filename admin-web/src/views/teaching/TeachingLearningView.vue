<script setup>
/**
 * 员工「我的学习」（`/workbench/staff/learning`，页面清单里 audience=staff、group=me）。
 *
 * 为什么单独一页而不是只在视频库里筛：视频库是「按菜品找做法」（临场查），这一页是
 * 「我还欠哪几条」（补课清单）。同一批数据两种读法，混在一页会让两边都读不顺。
 *
 * 数据两条，都是员工自己的 cookie，接口上没有 `employee_id` 可填：
 *   · `GET /api/teaching/me/overview`：本月学完几条 / 打开几次 / 有效看了多久 / 至今还欠几条
 *     / 最近学的三条（`learning_overview`，口径与本页下面两张清单同一份 watch_state）；
 *   · `GET /api/teaching/videos`：库里全部在架视频，每项带 `my`（state / coverage / completed）。
 *
 * 走 `staffRequest` 而不是管理端的 `api`：这一页只有员工会开，401 是「换台手机重新登录」，
 * 不该被管理端的登录跳转逻辑接走（同今天 / 整月 / 卫生那几页）。
 *
 * 三态口径与播放页、数据页同一处（ADR 0161）：未播放 / 看了没学完（有效覆盖 < 90%）/ 已学完。
 * 「已学完」只看**当前版本**——换了新版本，旧版本看过的那 90% 不再算数，这条会回到待学。
 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { useScopedStylesheet } from '../../composables/useScopedStylesheet'
import { staffRequest } from '../../utils/hygieneStaff'
import { formatClock, formatSpan, progressLevel, watchStateLabel } from '../../utils/teachingFormat'
import { TEACHING_HOME_PATH, teachingDetailPath } from '../../utils/teachingPaths'

useScopedStylesheet('/teaching.css')

const state = ref('loading') // loading | ready | error
const errorText = ref('')
const overview = ref(null)
const items = ref([])
const failedCovers = ref(new Set())

const stationTitle = ref({})

function stationMap(rows) {
  const map = {}
  for (const row of rows || []) map[row.slug] = row.title
  return map
}

// 待学：看过一半的排前面（离"学完"最近，回看一次就消条），没碰过的按库里顺序在后。
// 已学完：最近看的在前，方便回看。
const pending = computed(() => {
  const rows = items.value.filter((item) => (item.my?.state || 'untouched') !== 'learned')
  return rows.slice().sort((a, b) => {
    const rank = (row) => (row.my?.state === 'partial' ? 0 : 1)
    const diff = rank(a) - rank(b)
    if (diff) return diff
    return String(b.my?.last_at || '').localeCompare(String(a.my?.last_at || ''))
  })
})

const learned = computed(() =>
  items.value
    .filter((item) => item.my?.state === 'learned')
    .slice()
    .sort((a, b) => String(b.my?.last_at || '').localeCompare(String(a.my?.last_at || ''))),
)

const isEmployee = computed(() => Boolean(overview.value && overview.value.employee))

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

function cardMeta(item) {
  const parts = []
  if (item.dish_name) parts.push(item.dish_name)
  for (const slug of item.station_slugs || []) {
    const name = stationTitle.value[slug] || slug
    if (name) parts.push(name)
  }
  if (item.version?.duration_ms) parts.push(formatClock(item.version.duration_ms))
  return parts.join(' · ')
}

function playable(item) {
  return item?.version?.status === 'ready'
}

async function load() {
  state.value = 'loading'
  errorText.value = ''
  try {
    const [summary, library, options] = await Promise.all([
      staffRequest('/api/teaching/me/overview'),
      staffRequest('/api/teaching/videos'),
      // 岗位中文名只为卡片上那行小字，拿不到就不显示（别让它把整页打回错误态）。
      staffRequest('/api/teaching/options').catch(() => null),
    ])
    overview.value = summary || null
    items.value = Array.isArray(library?.items) ? library.items : []
    stationTitle.value = stationMap(options && options.stations)
    state.value = 'ready'
  } catch (err) {
    errorText.value = (err && err.message) || '读不出你的学习进度'
    state.value = 'error'
  }
}

onMounted(() => {
  document.title = '我的学习 · 厨务管家'
  load()
})
</script>

<template>
  <div class="tch-page">
    <header class="tch-head">
      <div class="tch-head-main">
        <p class="tch-kicker">菜品教学</p>
        <h1 class="tch-title">我的学习</h1>
        <p class="tch-lead">一条视频看到九成就记「已学完」。没看完的下次打开接着上次的位置。</p>
      </div>
      <div class="tch-head-actions">
        <RouterLink class="tch-btn is-sm" :to="TEACHING_HOME_PATH">去视频库</RouterLink>
        <button class="tch-btn is-ghost is-sm" type="button" :disabled="state === 'loading'" @click="load">
          刷新
        </button>
      </div>
    </header>

    <p v-if="state === 'error'" class="tch-error" role="alert">{{ errorText }}</p>

    <div v-if="state === 'loading'" class="tch-empty is-spaced">正在读你的学习进度…</div>

    <template v-else-if="state === 'ready'">
      <p v-if="!isEmployee" class="tch-empty is-spaced">
        这一页显示的是员工自己的学习进度。用员工账号登录后就能看到本月学了哪几条。
      </p>

      <template v-else>
        <div class="tch-stats">
          <div class="tch-stat">
            <div class="tch-stat-label">本月学完</div>
            <div class="tch-stat-num">{{ overview.month_videos }} 条</div>
            <div class="tch-stat-sub">打开 {{ overview.month_sessions }} 次</div>
          </div>
          <div class="tch-stat">
            <div class="tch-stat-label">本月有效观看</div>
            <div class="tch-stat-num">{{ formatSpan(overview.month_covered_ms) }}</div>
            <div class="tch-stat-sub">只算真看过的那几段</div>
          </div>
          <div class="tch-stat">
            <div class="tch-stat-label">学过</div>
            <div class="tch-stat-num">{{ overview.learned }} / {{ overview.total }}</div>
            <div class="tch-stat-sub">按现在的版本算</div>
          </div>
          <div class="tch-stat">
            <div class="tch-stat-label">还欠</div>
            <div class="tch-stat-num">{{ overview.pending }} 条</div>
            <div class="tch-stat-sub">{{ overview.pending ? '点下面接着看' : '都学完了' }}</div>
          </div>
        </div>

        <section class="tch-group">
          <div class="tch-group-head">
            <h2 class="tch-group-title">还没学完</h2>
            <span class="tch-group-count">{{ pending.length }} 条</span>
          </div>
          <div v-if="pending.length" class="tch-mine">
            <component
              :is="playable(item) ? RouterLink : 'div'"
              v-for="item in pending"
              :key="item.id"
              class="tch-mine-card"
              :to="playable(item) ? teachingDetailPath(item.id) : undefined"
            >
              <div class="tch-mine-thumb">
                <img
                  v-if="coverUrl(item) && !failedCovers.has(item.id)"
                  :src="coverUrl(item)"
                  :alt="item.title"
                  loading="lazy"
                  @error="markCoverFailed(item.id)"
                />
                <div v-else class="tch-cover-ph" aria-hidden="true">{{ initial(item) }}</div>
              </div>
              <div class="tch-mine-main">
                <span class="tch-mine-title">{{ item.title }}</span>
                <span class="tch-mine-meta">{{ cardMeta(item) }}</span>
                <span class="tch-badge" :class="item.my?.state === 'partial' ? 'is-partial' : 'is-muted'">
                  {{ watchStateLabel(item.my?.state) }}
                  <template v-if="item.my?.coverage">
                    · 有效 {{ Math.round(item.my.coverage * 100) }}%
                  </template>
                </span>
                <div class="tch-mine-bar" aria-hidden="true">
                  <i :class="`tch-lvl-${progressLevel(item.my?.coverage)}`"></i>
                </div>
              </div>
            </component>
          </div>
          <div v-else class="tch-empty">没有欠着的了 —— 库里每一条都学完了。</div>
        </section>

        <section class="tch-group">
          <div class="tch-group-head">
            <h2 class="tch-group-title">已学完</h2>
            <span class="tch-group-count">{{ learned.length }} 条</span>
          </div>
          <div v-if="learned.length" class="tch-mine">
            <component
              :is="playable(item) ? RouterLink : 'div'"
              v-for="item in learned"
              :key="item.id"
              class="tch-mine-card"
              :to="playable(item) ? teachingDetailPath(item.id) : undefined"
            >
              <div class="tch-mine-thumb">
                <img
                  v-if="coverUrl(item) && !failedCovers.has(item.id)"
                  :src="coverUrl(item)"
                  :alt="item.title"
                  loading="lazy"
                  @error="markCoverFailed(item.id)"
                />
                <div v-else class="tch-cover-ph" aria-hidden="true">{{ initial(item) }}</div>
              </div>
              <div class="tch-mine-main">
                <span class="tch-mine-title">{{ item.title }}</span>
                <span class="tch-mine-meta">{{ cardMeta(item) }}</span>
                <span class="tch-badge is-learned">{{ watchStateLabel('learned') }}</span>
              </div>
            </component>
          </div>
          <div v-else class="tch-empty">还没有学完的。看一条试试，九成就记一条。</div>
        </section>

        <p class="tch-note">
          换了新版本的教学视频要重新看一遍才算学会 —— 旧版本上的进度不会带到新版本。
        </p>
      </template>
    </template>
  </div>
</template>
