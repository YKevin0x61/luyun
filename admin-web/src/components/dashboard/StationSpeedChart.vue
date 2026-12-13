<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../../api/client'
import { useNudgePull } from '../../composables/useNudgePull'
import { useStationsStore } from '../../stores/stations'
import {
  buildLegendSelected,
  clipToLive,
  focusedSpeedZoom,
  mergeStationSpeedSeries,
  resolveLiveIndex,
  summarizeMergedSpeed,
  topMergedSpeedSlots,
} from '../../utils/stationSpeed'
import SvgIcon from '../SvgIcon.vue'

// 与旧 public/index.html 一致的具名常量（原 STATION_SPEED_WARNING_THRESHOLD/COLORS，L1506-1520）。
const STATION_SPEED_WARNING_THRESHOLD = 5 // 单/5分钟，超过即视为繁忙告警
const STATION_SPEED_COLORS = [
  '#22d3ee', '#fb923c', '#a78bfa', '#34d399', '#f472b6',
  '#fbbf24', '#60a5fa', '#f87171', '#4ade80', '#e879f9',
  '#38bdf8', '#facc15',
]
// 「合计」视图：所有档口逐槽位相加成一条线（算法见 utils/stationSpeed.js）。
// 合并线沿用调色板第一色 —— 它不与任何档口线同屏（两种视图互斥），不会混淆；
// 也不为这一条线新增裸色值（设计护栏按文件记账，见 styles/__tests__/designGuard.test.js）。
const MERGED_SERIES_NAME = '合计'
const MERGED_SERIES_COLOR = STATION_SPEED_COLORS[0]
// 合计视图的对照线：昨天 / 上周同日 / 上月同日。后端 aggregate_station_speed 已按这三个
// 日期各查一遍（compare_dates），这里只把每个口径的档口数据合并成整店曲线、按虚线画出来。
// 只出现在合计视图 —— 分档口视图不叠（6 个档口各 3 条会把图挤成一团，2026-11-19 定的口径）。
// 三条参考线与主线**不同线型**：灰=昨天、蓝=上周、黄=上月。四条线同线型时，交叉点只能
// 看见最后画的那条（z 高的合计线），07:00–11:00 那种密集尖峰区根本追不到某一条；虚线节奏
// 是颜色之外的第二层编码，两线重合也能看出「这里叠了两条」。
const MERGED_LINE_WIDTH = 3
const COMPARE_LINE_WIDTH = 2
// 尖峰锚点：单/5分钟 达到这个值才落一个 4px 圆点，否则整条线会变成一串点。
const PEAK_SYMBOL_THRESHOLD = 25
const PEAK_SYMBOL_SIZE = 4
const COMPARE_SERIES = [
  { type: 'yesterday', label: '昨天', color: '--text-dim', dash: [5, 3] },
  { type: 'last_week', label: '上周', color: '--blue', dash: [2, 2] },
  { type: 'last_month', label: '上月', color: '--yellow', dash: [8, 3, 2, 3] },
]

/** 从主题变量取色：一条参考线不值得新增裸色值（设计护栏按文件记账 hex 出现次数）。 */
function themeColor(name, fallback) {
  if (typeof getComputedStyle !== 'function') return fallback
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback
}
const MOBILE_BREAKPOINT_PX = 600
const RANK_TOP_N = 6
const PEAK_TOP_N = 4
const RESIZE_DEBOUNCE_MS = 100

const chartRef = ref(null)
const loadError = ref('')
const stationStats = ref([])
// false = 分档口（默认，和图表原先的行为一致）；true = 全部档口合并成一条「合计」曲线。
const mergedMode = ref(false)
// 最近一次接口结果：切换视图只在本地重绘，不再打一次请求。
const speedResult = ref(null)
let chartInstance = null
let echartsLib = null
let resizeTimer = null
let renderSeq = 0
// 用户手动拖过缩放块后记住视窗（dataZoom 的 start/end 百分比）：每次 nudge 重绘都会
// 重新 setOption，不记住的话拖到某段尖峰后过 30 秒就被抢回默认视窗。
let userZoom = null
// 用户点过图例后记住选择：合计视图默认把「上月」对比线关掉（早高峰它和上周最容易叠成
// 一条），但用户点开之后，nudge 重绘不能又把它关回去。
let userLegendSelected = null
const stationsStore = useStationsStore()

function stationSpeedColor(stationId, index) {
  return stationsStore.colorOf(stationId) || STATION_SPEED_COLORS[index % STATION_SPEED_COLORS.length]
}

function getSeries(result, stationId) {
  return (result.series || []).find((item) => item.station_id === stationId && item.type === 'today')
}

function buildStationStats(result) {
  return (result.stations || [])
    .map((stationId) => {
      const todaySeries = getSeries(result, stationId)
      const values = todaySeries?.data || []
      const total = values.reduce((sum, v) => sum + Number(v || 0), 0)
      const peak = Math.max(...values, 0)
      const peakIndex = values.indexOf(peak)
      const activeSlots = values.filter((v) => Number(v || 0) > 0).length
      return {
        stationId,
        stationName: stationsStore.nameOf(stationId),
        total,
        peak,
        peakTime: peakIndex >= 0 ? result.slots[peakIndex] : '—',
        avgActive: activeSlots ? total / activeSlots : 0,
      }
    })
    .sort((a, b) => b.total - a.total)
}

const rankingRows = computed(() => {
  const maxTotal = Math.max(...stationStats.value.map((s) => s.total), 1)
  return stationStats.value.slice(0, RANK_TOP_N).map((item, index) => ({
    ...item,
    percent: Math.round((item.total / maxTotal) * 100),
    color: stationSpeedColor(item.stationId, index),
  }))
})

const peakRows = computed(() =>
  stationStats.value.filter((item) => item.total > 0).slice(0, PEAK_TOP_N),
)

const mergedSummary = computed(() => summarizeMergedSpeed(speedResult.value))
const mergedPeakRows = computed(() => topMergedSpeedSlots(speedResult.value, PEAK_TOP_N))

function isMobileViewport() {
  return window.innerWidth < MOBILE_BREAKPOINT_PX
}

async function loadEcharts() {
  // 只 import 一次：切换「分档口 / 合计」要当场重绘，不该每次都等一次动态 import。
  if (!echartsLib) echartsLib = await import('echarts')
  return echartsLib
}

async function renderChart() {
  const seq = ++renderSeq
  try {
    const result = await api.get('/api/orders/station-speed')
    if (!result.success) throw new Error(result.detail || '档口进单速率加载失败')

    const echarts = await loadEcharts()
    if (seq !== renderSeq || !chartRef.value) return

    const stats = buildStationStats(result)
    speedResult.value = result
    stationStats.value = stats
    if (!chartInstance) {
      chartInstance = echarts.init(chartRef.value, null, { renderer: 'canvas' })
      // 用户拖过缩放块就记住：否则每次 nudge 重绘（30s / 有新单）都会把视窗抢回默认。
      chartInstance.on('datazoom', () => {
        if (!mergedMode.value) return
        const zoom = chartInstance.getOption().dataZoom?.[0]
        if (zoom && Number.isFinite(zoom.start)) userZoom = { start: zoom.start, end: zoom.end }
      })
      // 「还原」回到该口径的默认视窗，不再套用用户拖出来的窗口。
      chartInstance.on('restore', () => {
        userZoom = null
      })
      // 合计视图的对比线开关由用户决定：不记住的话，下次 nudge 重绘会把点开的上月线关回去。
      chartInstance.on('legendselectchanged', (event) => {
        if (!mergedMode.value) return
        userLegendSelected = { ...event.selected }
      })
    }
    paintChart(result, stats)
    loadError.value = ''
  } catch (e) {
    // 图表加载失败不影响仪表盘其余部分
    if (seq !== renderSeq) return
    console.warn('档口速率图表加载失败', e)
    loadError.value = e.message || '档口进单速率加载失败'
  }
}

/** 用已经拿到的数据重绘：数据刷新与「分档口 / 合计」切换共用这一条绘制路径。 */
function paintChart(result, stats = buildStationStats(result)) {
  if (!chartInstance) return
  const sortedStations = stats.map((s) => s.stationId)
  const isMobile = isMobileViewport()
    // 顶部多留 12px：峰值标注（markPoint）与自动密排的 x 轴标签都要落在绘图区外沿。
    const gridCfg = isMobile
      ? { top: 34, left: 32, right: 8, bottom: 56 }
      : { top: 48, left: 50, right: 20, bottom: 82 }
    const axisFont = isMobile ? 9 : 11
    const legendFont = isMobile ? 9 : 11
    // 「今天走到哪一格」：两个视图共用一个裁剪点（后端 live_slot 优先，旧接口退回最后出单槽）。
    const liveIndex = resolveLiveIndex(result)

    const chartSeries = []
    const legendData = []
    // 合计视图默认关掉的那条对比线（上月）：早高峰四条线叠得最密，先看三条。
    let defaultOffLegendName = ''
    if (mergedMode.value) {
      // 合计口径：各档口今日进单按槽位求和，只画一条线。求和线性可加，口径直接继承后端。
      const merged = mergeStationSpeedSeries(result)
      legendData.push(MERGED_SERIES_NAME)
      // 今日还没收档时，拿「今天到此刻」去比「昨天全天」是不公平的：所有线都裁到 liveIndex，
      // 同一时间窗内对比，右侧也不会留下一条「今天还没发生」的假 0 线。
      const mainData = clipToLive(merged.data, liveIndex)
      // 先铺对比线、后压今日线：今日线带面积填充，画在上面才不会把历史参考线盖掉。
      COMPARE_SERIES.forEach(({ type, label, color, dash }) => {
        const compare = mergeStationSpeedSeries(result, type)
        // 该对比日零单量时后端不会给系列；合并结果全 0 就跳过，不留一条贴地的死线。
        if (!compare.data.some((value) => value > 0)) return
        const date = result.compare_dates?.[type] || ''
        const name = date ? `${label} ${date.slice(5)}` : label
        const lineColor = themeColor(color, MERGED_SERIES_COLOR)
        // 上月拉得最远、对当天走势的参考价值最低，默认置灰，用户点图例再打开。
        if (type === 'last_month') defaultOffLegendName = name
        legendData.push(name)
        chartSeries.push({
          id: `station-merged-${type}`,
          name,
          type: 'line',
          // 0.2 张力 + monotone：单槽尖峰不再被贝塞尔过冲顶高，峰顶像素就是数据值。
          smooth: 0.2,
          smoothMonotone: 'x',
          data: clipToLive(compare.data, liveIndex),
          lineStyle: { width: COMPARE_LINE_WIDTH, color: lineColor, type: dash },
          itemStyle: { color: lineColor, opacity: 0.85 },
          showSymbol: false,
          // 悬停任一条时其余淡出，交叉最密处也能逐条读。
          emphasis: { focus: 'series' },
          z: 1,
        })
      })
      chartSeries.push({
        id: 'station-merged',
        name: MERGED_SERIES_NAME,
        type: 'line',
        smooth: 0.2,
        smoothMonotone: 'x',
        data: mainData,
        lineStyle: { width: MERGED_LINE_WIDTH },
        itemStyle: { color: MERGED_SERIES_COLOR },
        showSymbol: true,
        symbol: 'circle',
        // 只在尖峰落锚点：四条线挤在一起时，圆点让视线能顺着找回自己那条。
        symbolSize: (value) => (Number(value) >= PEAK_SYMBOL_THRESHOLD ? PEAK_SYMBOL_SIZE : 0),
        areaStyle: { color: MERGED_SERIES_COLOR, opacity: 0.05 },
        emphasis: { focus: 'series' },
        // 峰值直接标在图上：不悬停也要能读出今天最高是多少。
        markPoint: {
          symbol: 'circle',
          symbolSize: 8,
          data: [{ type: 'max', name: '峰值' }],
          label: { show: true, position: 'top', fontSize: axisFont, formatter: (param) => `${param.value} 单` },
          itemStyle: { color: MERGED_SERIES_COLOR, borderColor: 'transparent' },
        },
        z: 3,
      })
    } else {
      sortedStations.forEach((stationId, index) => {
        const seriesItem = getSeries(result, stationId)
        if (!seriesItem) return
        const name = stationsStore.nameOf(stationId)
        const color = stationSpeedColor(stationId, index)
        legendData.push(name)
        chartSeries.push({
          id: `station-${stationId}`,
          name,
          type: 'line',
          smooth: 0.2,
          smoothMonotone: 'x',
          data: clipToLive(seriesItem.data, liveIndex),
          lineStyle: { width: 2.5 },
          itemStyle: { color },
          showSymbol: false,
          areaStyle: { color, opacity: 0.06 },
        })
      })
    }

    if (!mergedMode.value) {
      // 警戒线是「单个档口 5 分钟 5 单」的繁忙线：合计口径下整条曲线都会落在红区里，没有信息量，隐藏。
      chartSeries.push({
        id: 'warning-area',
        name: '警戒区',
        type: 'line',
        data: (result.slots || []).map(() => null),
        lineStyle: { width: 0 },
        itemStyle: { color: 'transparent' },
        showSymbol: false,
        markArea: {
          silent: true,
          data: [
            [
              { yAxis: STATION_SPEED_WARNING_THRESHOLD, itemStyle: { color: 'rgba(239, 68, 68, 0.15)' } },
              { yAxis: 9999 },
            ],
          ],
        },
        markLine: {
          silent: true,
          symbol: 'none',
          label: { color: '#ef4444', formatter: `警戒线 ${STATION_SPEED_WARNING_THRESHOLD}` },
          lineStyle: { color: '#ef4444', type: 'dashed', width: 1 },
          data: [{ yAxis: STATION_SPEED_WARNING_THRESHOLD }],
        },
        z: 0,
      })
    }

    chartInstance.setOption(
      {
        backgroundColor: 'transparent',
        tooltip: {
          trigger: 'axis',
          // 5 分钟一格，整列高亮比一条细线更能说明「这一列就是这一格」。
          axisPointer: { type: 'shadow' },
          formatter(params) {
            const timeLabel = result.slots?.[params[0]?.dataIndex] || ''
            // 合计是主角，固定排第一行；对比线跟在后面（分档口视图没有合计系列，顺序不变）。
            // 警戒区那条是 markArea 的占位系列，没有数值，不该出现在读数里。
            const ordered = [...params]
              .filter((param) => param.seriesId !== 'warning-area')
              .sort(
                (a, b) => (a.seriesName === MERGED_SERIES_NAME ? 0 : 1) - (b.seriesName === MERGED_SERIES_NAME ? 0 : 1),
              )
            let html = `<b>${timeLabel}</b><br/>`
            ordered.forEach((param) => {
              // 没发生（null）与真 0（有槽位没单）是两回事：前者 —，后者 0 单。
              // 以前只输出 value > 0 的行，行数随槽位跳动，读数得先数行。
              const valueText = param.value == null ? '—' : `${param.value} 单`
              html += `<span style="display:inline-block;margin-right:5px;border-radius:50%;width:10px;height:10px;background:${param.color};"></span>${param.seriesName}: <b>${valueText}</b><br/>`
            })
            return html || timeLabel
          },
        },
        toolbox: isMobile
          ? { show: false }
          : {
              right: 8,
              top: 0,
              feature: {
                dataZoom: { yAxisIndex: 'none' },
                restore: {},
                saveAsImage: { backgroundColor: '#111827' },
              },
              iconStyle: { borderColor: '#9ca3af' },
            },
        legend: {
          data: legendData,
          // 上月线默认不画（图例项保留、置灰），点一下打开；用户点过就按他的选择。
          selected: buildLegendSelected(legendData, defaultOffLegendName, userLegendSelected),
          bottom: isMobile ? 4 : 24,
          type: isMobile ? 'scroll' : 'plain',
          pageIconColor: '#9ca3af',
          pageTextStyle: { color: '#9ca3af' },
          textStyle: { color: '#9ca3af', fontSize: legendFont },
          inactiveColor: '#4b5563',
          itemWidth: isMobile ? 10 : 14,
          itemHeight: isMobile ? 6 : 10,
          itemGap: isMobile ? 6 : 14,
        },
        grid: gridCfg,
        xAxis: {
          type: 'category',
          // 传完整 slots：标签密度交给 interval:'auto' + hideOverlap，放大后自己变密。
          // 以前「先按 index%12 置空、再叠 interval:11」是双重稀疏，缩放后仍只有几个标签。
          data: result.slots || [],
          axisLine: { lineStyle: { color: '#374151' } },
          axisLabel: { color: '#9ca3af', fontSize: axisFont, interval: 'auto', hideOverlap: true },
          splitLine: { show: false },
        },
        yAxis: {
          type: 'value',
          minInterval: 1,
          axisLine: { show: false },
          axisLabel: { color: '#9ca3af', fontSize: axisFont },
          splitLine: { lineStyle: { color: '#1f2937', type: 'dashed' } },
          max(value) {
            const base = Math.max(10, value.max + 2, STATION_SPEED_WARNING_THRESHOLD + 2)
            // 合计口径峰值常落在警戒线上方很远，轴顶取整到 10 的倍数，免得出现 43/40 这种紧贴的两档标签。
            return mergedMode.value ? Math.ceil(base / 10) * 10 : base
          },
        },
        dataZoom: buildDataZoom(result, liveIndex, isMobile),
        series: chartSeries,
      },
      { notMerge: false, replaceMerge: ['series'], lazyUpdate: true },
    )
}

/**
 * 缩放视窗：用户拖过就用他拖的，否则聚焦「首个出单槽位 → 当前槽位」。
 *
 * 不缩放时要显式给 0/100：省略 start/end 会让 echarts 保留上一次的窗口，
 * 切回「全时段」就回不去了。
 */
function buildDataZoom(result, liveIndex, isMobile) {
  const window = userZoom || focusedSpeedZoom(result, liveIndex)
  const range = window ? { start: window.start, end: window.end } : { start: 0, end: 100 }
  const inside = { type: 'inside', xAxisIndex: 0, filterMode: 'none', ...range }
  if (isMobile) return [inside]
  return [
    inside,
    {
      type: 'slider',
      xAxisIndex: 0,
      height: 18,
      bottom: 0,
      borderColor: '#374151',
      fillerColor: 'rgba(99,102,241,0.18)',
      textStyle: { color: '#9ca3af' },
      ...range,
    },
  ]
}

/** 切换统计口径：数据已经拿到，只重绘，不重新请求。 */
function setMergedMode(next) {
  if (mergedMode.value === next) return
  mergedMode.value = next
  // 两种视图的有单区间不同，切换即回到该视图自己的默认视窗与默认图例。
  userZoom = null
  userLegendSelected = null
  if (speedResult.value) paintChart(speedResult.value)
}

function handleResize() {
  if (resizeTimer) clearTimeout(resizeTimer)
  resizeTimer = setTimeout(() => {
    // 移动端断点跨越需要切换 toolbox/legend/grid 布局，做整段重渲染而非单纯 resize()。
    renderChart()
  }, RESIZE_DEBOUNCE_MS)
}

// dashboard nudge 已由 orders/tables 变更合并触发，只订阅一次即可。
useNudgePull({
  id: 'dashboard-station-speed',
  topics: ['dashboard'],
  pull: renderChart,
  immediate: true,
})

onMounted(() => {
  window.addEventListener('resize', handleResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', handleResize)
  if (resizeTimer) clearTimeout(resizeTimer)
  chartInstance?.dispose()
})
</script>

<template>
  <div class="card">
    <div class="panel-title station-speed-head">
      <span><SvgIcon name="trending-up" :size="16" /> 档口进单速率</span>
      <div class="station-speed-actions">
        <div class="ss-mode" role="group" aria-label="档口统计维度">
          <button
            type="button"
            class="ss-mode-btn"
            :class="{ 'is-on': !mergedMode }"
            :aria-pressed="String(!mergedMode)"
            @click="setMergedMode(false)"
          >
            分档口
          </button>
          <button
            type="button"
            class="ss-mode-btn"
            :class="{ 'is-on': mergedMode }"
            :aria-pressed="String(mergedMode)"
            @click="setMergedMode(true)"
          >
            合计
          </button>
        </div>
        <span class="badge">实时</span>
      </div>
    </div>
    <div v-if="loadError" class="empty-state" style="padding:24px">{{ loadError }}</div>
    <template v-else>
      <div ref="chartRef" style="width:100%;height:280px"></div>
      <div class="station-speed-insights">
        <template v-if="mergedMode">
          <div class="station-speed-insight-card">
            <div class="station-speed-insight-title"><span>合计概览</span><span>全部档口</span></div>
            <div class="ss-summary">
              <div class="ss-summary-row"><span>今日合计</span><b>{{ mergedSummary.total }} 单</b></div>
              <div class="ss-summary-row"><span>峰值</span><b>{{ mergedSummary.peak }} 单/5分钟</b></div>
              <div class="ss-summary-row"><span>峰值时段</span><b>{{ mergedSummary.peakTime }}</b></div>
              <div class="ss-summary-row"><span>活跃时段均值</span><b>{{ mergedSummary.avgActive.toFixed(1) }} 单/5分钟</b></div>
            </div>
          </div>
          <div class="station-speed-insight-card">
            <div class="station-speed-insight-title"><span>峰值时段</span><span>合计口径</span></div>
            <div v-if="!mergedPeakRows.length" class="empty-state ss-empty">暂无峰值数据</div>
            <div v-else class="ss-peak-list">
              <div v-for="item in mergedPeakRows" :key="item.time" class="ss-peak-row">
                <b>{{ item.time }}</b>
                <span>合计 {{ item.value }} 单/5分钟</span>
              </div>
            </div>
          </div>
        </template>
        <template v-else>
          <div class="station-speed-insight-card">
            <div class="station-speed-insight-title"><span>档口进单排行</span><span>按今日总单量</span></div>
            <div v-if="!rankingRows.length" class="empty-state" style="padding:18px 0">暂无排行数据</div>
            <div v-else style="display:flex;flex-direction:column;gap:6px">
              <div v-for="(item, index) in rankingRows" :key="item.stationId" style="display:flex;align-items:center;gap:8px;font-size:12px">
                <span style="width:20px;color:var(--text-dim)">#{{ index + 1 }}</span>
                <span style="width:64px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ item.stationName }}</span>
                <div class="bar-track" style="flex:1">
                  <div class="bar-fill" :style="{ width: item.percent + '%', background: item.color }"></div>
                </div>
                <b style="width:28px;text-align:right">{{ item.total }}</b>
              </div>
            </div>
          </div>
          <div class="station-speed-insight-card">
            <div class="station-speed-insight-title"><span>峰值分析</span><span>警戒线 {{ STATION_SPEED_WARNING_THRESHOLD }} 单/5分钟</span></div>
            <div v-if="!peakRows.length" class="empty-state" style="padding:18px 0">暂无峰值数据</div>
            <div v-else style="display:flex;flex-direction:column;gap:6px">
              <div
                v-for="item in peakRows"
                :key="item.stationId"
                style="display:flex;flex-direction:column;gap:2px;padding:6px 8px;border-radius:8px;background:var(--card2);font-size:11px"
              >
                <b>{{ item.peakTime }}</b>
                <span style="color:var(--text-dim)">{{ item.stationName }} · 峰值 {{ item.peak }} 单 · 均值 {{ item.avgActive.toFixed(1) }}</span>
              </div>
            </div>
          </div>
        </template>
      </div>
    </template>
  </div>
</template>

<style scoped>
.station-speed-head {
  justify-content: space-between;
  flex-wrap: wrap;
  row-gap: 6px;
}
.station-speed-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}
/* 分段切换：两个按钮同宽靠内容撑开，选中态只换字色 + 内描边，不引入新色值。 */
.ss-mode {
  display: inline-flex;
  padding: 2px;
  border-radius: 999px;
  background: var(--card2);
  border: 1px solid var(--border);
}
.ss-mode-btn {
  border: 0;
  background: transparent;
  color: var(--text-dim);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  padding: 6px 11px;
  border-radius: 999px;
  cursor: pointer;
}
.ss-mode-btn.is-on {
  color: var(--text);
  box-shadow: inset 0 0 0 1px var(--accent);
}
.ss-mode-btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.station-speed-insights {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 10px;
}
@media (max-width: 700px) {
  .station-speed-insights { grid-template-columns: 1fr; }
  .station-speed-head .badge { display: none; }
}
.station-speed-insight-card {
  background: var(--card2);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px;
}
.station-speed-insight-title {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--text-dim);
  margin-bottom: 8px;
}
.ss-summary {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
}
.ss-summary-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.ss-summary-row > span:first-child {
  color: var(--text-dim);
  font-size: 11px;
}
.ss-peak-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ss-peak-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 8px;
  background: var(--card2);
  font-size: 11px;
}
.ss-peak-row > span:last-child {
  color: var(--text-dim);
}
.ss-empty {
  padding: 18px 0;
}
</style>
