<script setup>
// 菜品沽清 / 限量面板（移动银台）
//
// 只做两件事：看现在哪些菜被沽清或限量、把某一行解除。
// 新增沽清/限量要 itemId，暂时不在这个面板里做（免得手填 id 出错）。
//
// 写接口的回执不可信（服务端对错误字段名也回「沽清成功」），所以后端
// 会在提交后复核状态并返回 confirmed，这里如实显示它。
import { ref } from 'vue'
import { api } from '../../api/client'

const loading = ref(false)
const error = ref('')
const notice = ref('')
const status = ref(null)
const methodStatus = ref(null)
const busyKey = ref('')

const SELLOUT_COLUMNS = [
  { key: 'itemName', label: '菜品' },
]
const LIMIT_COLUMNS = [
  { key: 'itemName', label: '菜品' },
]

async function load() {
  loading.value = true
  error.value = ''
  try {
    // 菜品与做法是两套端点：前者只返回已沽清的，后者返回全部做法（带 isSellout）
    const [items, methods] = await Promise.all([
      api.get('/api/pos/menu/status'),
      api.get('/api/pos/menu/methods'),
    ])
    status.value = items
    methodStatus.value = methods
  } catch (e) {
    error.value = e?.message || '读取菜品状态失败'
  } finally {
    loading.value = false
  }
}

async function clearSellout(itemId) {
  busyKey.value = `sellout:${itemId}`
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post('/api/pos/menu/sellout', {
      item_ids: [itemId],
      sellout: false,
    })
    notice.value = res?.confirmed ? '已解除沽清' : '服务端回执成功但状态未变，请刷新后再试'
    await load()
  } catch (e) {
    error.value = e?.message || '解除沽清失败'
  } finally {
    busyKey.value = ''
  }
}

async function clearMethodSellout(methodId) {
  busyKey.value = `method:${methodId}`
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post('/api/pos/menu/method-sellout', {
      method_ids: [methodId],
      sellout: false,
    })
    notice.value = res?.confirmed ? '已解除做法沽清' : '服务端回执成功但状态未变，请刷新后再试'
    await load()
  } catch (e) {
    error.value = e?.message || '解除做法沽清失败'
  } finally {
    busyKey.value = ''
  }
}

async function clearLimit(itemId) {
  busyKey.value = `limit:${itemId}`
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post('/api/pos/menu/limit', {
      item_ids: [itemId],
      limit: false,
    })
    notice.value = res?.confirmed ? '已解除限量' : '服务端回执成功但状态未变，请刷新后再试'
    await load()
  } catch (e) {
    error.value = e?.message || '解除限量失败'
  } finally {
    busyKey.value = ''
  }
}
</script>

<template>
  <div class="menu-panel">
    <div class="menu-panel__head">
      <div>
        <h4>菜品沽清 / 限量 / 做法沽清</h4>
        <p class="hint">
          这里显示门店此刻被沽清、被限量的菜品和被沽清的做法，解除会立刻生效。
          数据来自移动银台，需要上面「设备凭据」四项填好。
        </p>
      </div>
      <button class="btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '读取中…' : '刷新' }}
      </button>
    </div>

    <p v-if="error" class="feedback feedback--error">{{ error }}</p>
    <p v-else-if="notice" class="feedback">{{ notice }}</p>

    <template v-if="status">
      <div class="menu-panel__block">
        <div class="menu-panel__title">
          沽清 <span class="count">{{ status.sellout_count }}</span>
        </div>
        <p v-if="!status.sellouts.length" class="empty">当前没有沽清的菜品</p>
        <ul v-else class="rows">
          <li v-for="row in status.sellouts" :key="`s-${row.itemId}`" class="row">
            <span class="row__name">{{ row.itemName || row.itemId }}</span>
            <span class="row__meta">{{ row.itemCode || '' }}</span>
            <button
              class="btn btn--sm"
              type="button"
              :disabled="busyKey === `sellout:${row.itemId}`"
              @click="clearSellout(row.itemId)"
            >
              {{ busyKey === `sellout:${row.itemId}` ? '处理中…' : '解除沽清' }}
            </button>
          </li>
        </ul>
      </div>

      <div class="menu-panel__block">
        <div class="menu-panel__title">
          做法沽清 <span class="count">{{ methodStatus?.sellout_count ?? 0 }}</span>
        </div>
        <p v-if="!methodStatus?.sellouts?.length" class="empty">当前没有沽清的做法</p>
        <ul v-else class="rows">
          <li
            v-for="row in methodStatus.sellouts"
            :key="`m-${row.id}`"
            class="row"
          >
            <span class="row__name">{{ row.name || row.id }}</span>
            <span class="row__meta">{{ row.code || '' }}</span>
            <button
              class="btn btn--sm"
              type="button"
              :disabled="busyKey === `method:${row.id}`"
              @click="clearMethodSellout(String(row.id))"
            >
              {{ busyKey === `method:${row.id}` ? '处理中…' : '解除沽清' }}
            </button>
          </li>
        </ul>
      </div>

      <div class="menu-panel__block">
        <div class="menu-panel__title">
          限量 <span class="count">{{ status.limit_count }}</span>
        </div>
        <p v-if="!status.limits.length" class="empty">当前没有限量的菜品</p>
        <ul v-else class="rows">
          <li v-for="row in status.limits" :key="`l-${row.itemId}`" class="row">
            <span class="row__name">{{ row.itemName || row.itemId }}</span>
            <span class="row__meta">剩 {{ row.restQuantity ?? '-' }} 份</span>
            <button
              class="btn btn--sm"
              type="button"
              :disabled="busyKey === `limit:${row.itemId}`"
              @click="clearLimit(row.itemId)"
            >
              {{ busyKey === `limit:${row.itemId}` ? '处理中…' : '解除限量' }}
            </button>
          </li>
        </ul>
      </div>
    </template>
  </div>
</template>

<style scoped>
.menu-panel {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px dashed var(--border);
}

.menu-panel__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.menu-panel h4 {
  margin: 0 0 6px;
  font-size: var(--fs-13, 13px);
  font-weight: 600;
}

.menu-panel .hint {
  margin: 0;
  font-size: var(--fs-12, 12px);
  line-height: 1.6;
  opacity: 0.72;
  max-width: 620px;
}

.menu-panel__block {
  margin-top: 14px;
}

.menu-panel__title {
  font-size: var(--fs-12, 12px);
  font-weight: 600;
  margin-bottom: 6px;
}

.menu-panel__title .count {
  margin-left: 4px;
  opacity: 0.7;
}

.rows {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.row {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: var(--fs-12, 12px);
}

.row__name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.row__meta {
  flex: 0 0 auto;
  opacity: 0.66;
}

.empty {
  margin: 0;
  font-size: var(--fs-12, 12px);
  opacity: 0.6;
}

.feedback {
  margin: 10px 0 0;
  font-size: var(--fs-12, 12px);
}

.feedback--error {
  color: var(--danger-bright, currentColor);
}

.btn--sm {
  padding: 2px 10px;
  font-size: var(--fs-12, 12px);
}
</style>
