<script setup>
/**
 * 通用下拉（自绘，不用原生 <select>）。
 *
 * 原生 select 的弹层由系统画：深灰底、白字、蓝色高亮，跟 luyun 的纸色主题不是一套。
 * 这里用按钮 + 浮层自己画，键盘、触摸、读屏都按 listbox 走。
 *
 * 浮层是触发按钮的兄弟节点（`.luyun-select` 是 relative），宽度贴着触发按钮，
 * 所以位置交给 CSS，JS 只判断「往上翻还是往下开」——纵向放不下时翻到按钮上方。
 * 容器若有 overflow 裁剪，浮层会跟着被裁；这类容器里用请自己确认（备货计划的
 * `.pp` 只裁横向，纵向是 visible，不影响）。
 */
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'

const props = defineProps({
  modelValue: { type: [String, Number], default: '' },
  options: { type: Array, default: () => [] },
  placeholder: { type: String, default: '请选择' },
  ariaLabel: { type: String, default: '选择' },
  disabled: { type: Boolean, default: false },
  id: { type: String, default: undefined },
})

const emit = defineEmits(['update:modelValue', 'change'])

const uid = useId()
const triggerId = computed(() => props.id || `${uid}-trigger`)
const menuId = `${uid}-menu`
const optionId = (index) => `${uid}-option-${index}`

const triggerRef = ref(null)
const menuRef = ref(null)
const open = ref(false)
const activeIndex = ref(0)
const dropUp = ref(false)
const menuMax = ref('')

const selectedIndex = computed(() =>
  props.options.findIndex((option) => String(option.value) === String(props.modelValue)),
)
const selectedOption = computed(() => props.options[selectedIndex.value] || null)
const displayLabel = computed(() => selectedOption.value?.label || props.placeholder)
const activeDescendant = computed(() => (open.value ? optionId(activeIndex.value) : undefined))

/**
 * 视口底部固定条（工作台的手机底栏）会盖住滚动容器，但不算它的裁剪边界：
 * `.page-body` 的 rect 一直到底，浮层按它算就会画到底栏下面。这里从底边往上
 * 找横跨半屏、矮于 40vh 的 fixed 节点，用它的 top 收紧边界。
 */
function fixedBottomTop() {
  if (typeof document.elementsFromPoint !== 'function') return window.innerHeight
  const x = window.innerWidth / 2
  const y = window.innerHeight - 1
  let hits = []
  try {
    hits = document.elementsFromPoint(x, y) || []
  } catch {
    return window.innerHeight
  }
  for (const hit of hits) {
    if (menuRef.value?.contains(hit) || triggerRef.value?.contains(hit)) continue
    let node = hit
    while (node && node !== document.documentElement) {
      if (getComputedStyle(node).position === 'fixed') {
        const rect = node.getBoundingClientRect()
        if (rect.top > 0 && rect.height > 0 && rect.height <= window.innerHeight * 0.4 && rect.width >= window.innerWidth * 0.5) {
          return rect.top
        }
      }
      node = node.parentElement
    }
  }
  return window.innerHeight
}

/**
 * 最近一个会裁剪的祖先（滚动容器 overflowY !== visible）的可视上下边界。
 *
 * 不能只看 window：工作台的滚动落在 .page-body 这类内部容器上，浮层是它的
 * 绝对定位子孙、超出就被裁。找不到这样的祖先时退回视口。
 */
function clipBounds(el) {
  let node = el?.parentElement
  while (node) {
    if (getComputedStyle(node).overflowY !== 'visible') {
      const rect = node.getBoundingClientRect()
      return { top: rect.top, bottom: Math.min(rect.bottom, fixedBottomTop()) }
    }
    node = node.parentElement
  }
  return { top: 0, bottom: Math.min(window.innerHeight, fixedBottomTop()) }
}

/** 下方放不下一行半、上边更宽敞时往上翻，免得贴底被底栏或容器边缘裁掉。 */
function updateDropUp() {
  const rect = triggerRef.value?.getBoundingClientRect()
  if (!rect) return
  const bounds = clipBounds(triggerRef.value)
  const below = Math.max(0, bounds.bottom - rect.bottom - 8)
  const above = Math.max(0, rect.top - bounds.top - 8)
  dropUp.value = below < 160 && above > below
  menuMax.value = `${Math.max(120, Math.min(320, Math.round(dropUp.value ? above : below)))}px`
  nextTick(() => {
    if (menuRef.value) menuRef.value.style.maxHeight = menuMax.value
  })
}

function scrollActiveIntoView() {
  nextTick(() => {
    const el = menuRef.value?.querySelector(`[data-index="${activeIndex.value}"]`)
    el?.scrollIntoView?.({ block: 'nearest' })
  })
}

function openMenu(startOffset = 0) {
  if (props.disabled || !props.options.length) return
  updateDropUp()
  open.value = true
  const base = selectedIndex.value >= 0 ? selectedIndex.value : 0
  activeIndex.value = Math.min(Math.max(base + startOffset, 0), props.options.length - 1)
  nextTick(scrollActiveIntoView)
}

function closeMenu(restoreFocus = false) {
  if (!open.value) return
  open.value = false
  if (restoreFocus) nextTick(() => triggerRef.value?.focus())
}

function toggleMenu() {
  if (open.value) closeMenu()
  else openMenu()
}

function pick(option) {
  if (option.disabled) return
  closeMenu(true)
  if (String(option.value) === String(props.modelValue)) return
  emit('update:modelValue', option.value)
  emit('change', option.value)
}

function moveActive(step) {
  if (!props.options.length) return
  const count = props.options.length
  let next = activeIndex.value
  for (let i = 0; i < count; i += 1) {
    next = Math.min(Math.max(next + step, 0), count - 1)
    if (!props.options[next]?.disabled) break
    if (next === 0 || next === count - 1) break
  }
  activeIndex.value = next
  scrollActiveIntoView()
}

function onTriggerKeydown(event) {
  if (props.disabled) return
  if (event.key === 'Escape') {
    if (open.value) {
      event.preventDefault()
      closeMenu(true)
    }
    return
  }
  if (!open.value) {
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      openMenu(1)
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      openMenu(-1)
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      openMenu()
    }
    return
  }
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    moveActive(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    moveActive(-1)
  } else if (event.key === 'Home') {
    event.preventDefault()
    activeIndex.value = 0
    scrollActiveIntoView()
  } else if (event.key === 'End') {
    event.preventDefault()
    activeIndex.value = props.options.length - 1
    scrollActiveIntoView()
  } else if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    const option = props.options[activeIndex.value]
    if (option) pick(option)
  } else if (event.key === 'Tab') {
    closeMenu()
  }
}

function onDocumentPointerDown(event) {
  if (!open.value) return
  if (menuRef.value?.contains(event.target) || triggerRef.value?.contains(event.target)) return
  closeMenu()
}

function onDocumentKeydown(event) {
  if (event.key === 'Escape') closeMenu(true)
}

watch(open, (isOpen) => {
  if (isOpen) {
    document.addEventListener('pointerdown', onDocumentPointerDown, true)
    document.addEventListener('keydown', onDocumentKeydown)
    window.addEventListener('resize', updateDropUp)
  } else {
    document.removeEventListener('pointerdown', onDocumentPointerDown, true)
    document.removeEventListener('keydown', onDocumentKeydown)
    window.removeEventListener('resize', updateDropUp)
  }
})

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocumentPointerDown, true)
  document.removeEventListener('keydown', onDocumentKeydown)
  window.removeEventListener('resize', updateDropUp)
})
</script>

<template>
  <div class="luyun-select" :class="{ 'is-open': open, 'is-up': dropUp }">
    <button
      :id="triggerId"
      ref="triggerRef"
      type="button"
      class="luyun-select-trigger"
      :disabled="disabled"
      aria-haspopup="listbox"
      :aria-expanded="open ? 'true' : 'false'"
      :aria-controls="menuId"
      :aria-label="ariaLabel"
      :aria-activedescendant="activeDescendant"
      @click="toggleMenu"
      @keydown="onTriggerKeydown"
    >
      <span class="luyun-select-value" :class="{ 'is-placeholder': !selectedOption }">{{ displayLabel }}</span>
      <svg
        class="luyun-select-chevron"
        viewBox="0 0 12 12"
        aria-hidden="true"
        focusable="false"
      >
        <path d="M2 4.5 6 8.5 10 4.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
    </button>

    <div
      v-if="open"
      :id="menuId"
      ref="menuRef"
      class="luyun-select-menu"
      role="listbox"
      :aria-label="ariaLabel"
    >
      <div
        v-for="(option, index) in options"
        :id="optionId(index)"
        :key="String(option.value)"
        class="luyun-select-option"
        :class="{ 'is-active': index === activeIndex, 'is-selected': index === selectedIndex, 'is-disabled': option.disabled }"
        role="option"
        :aria-selected="index === selectedIndex ? 'true' : 'false'"
        :data-index="index"
        :data-value="String(option.value)"
        :aria-disabled="option.disabled ? 'true' : 'false'"
        @click="pick(option)"
        @mouseenter="activeIndex = index"
      >
        <span class="luyun-select-option-label">{{ option.label }}</span>
        <svg
          v-if="index === selectedIndex"
          class="luyun-select-check"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2.4"
          aria-hidden="true"
          focusable="false"
        >
          <polyline points="5 12 10 17 19 7" />
        </svg>
      </div>
    </div>
  </div>
</template>

<style scoped>
.luyun-select {
  position: relative;
  width: 100%;
  min-width: 0;
}

.luyun-select-trigger {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 44px;
  padding: 0 12px;
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-1);
  color: var(--ink);
  font: inherit;
  font-size: var(--fs-13);
  font-weight: 600;
  line-height: 1.2;
  text-align: left;
  cursor: pointer;
}

.luyun-select-trigger:hover {
  border-color: var(--action);
}

.luyun-select-trigger:focus-visible {
  outline: 2px solid var(--action);
  outline-offset: 2px;
}

.luyun-select.is-open .luyun-select-trigger {
  border-color: var(--action);
}

/* 打开时边框已经变橙，再叠一圈焦点环就成了双框；关掉后 outline 会自己回来。 */
.luyun-select.is-open .luyun-select-trigger:focus-visible {
  outline: none;
}

.luyun-select-trigger:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.luyun-select-value {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.luyun-select-value.is-placeholder {
  font-weight: 500;
  color: var(--ink-faint);
}

.luyun-select-chevron {
  flex: none;
  width: 12px;
  height: 12px;
  color: var(--ink-faint);
  transition: transform 0.15s ease;
}

.luyun-select.is-open .luyun-select-chevron {
  transform: rotate(180deg);
}

/* 宽度贴着触发按钮（`.luyun-select` 与它同宽）；高于 7 行就内部滚，手机上不超过半屏。 */
.luyun-select-menu {
  position: absolute;
  z-index: var(--z-dialog);
  top: calc(100% + 6px);
  right: 0;
  left: 0;
  /* JS 会按触发按钮上下的实际空间直接收紧 max-height；这里的值是未测到时的上限。 */
  max-height: min(320px, 50vh);
  overflow-y: auto;
  padding: 4px;
  border: var(--edge-w) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-1);
  box-shadow: var(--paper-shadow);
  -webkit-overflow-scrolling: touch;
}

.luyun-select.is-up .luyun-select-menu {
  top: auto;
  bottom: calc(100% + 6px);
}

.luyun-select-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 44px;
  padding: 0 10px 0 12px;
  border-radius: 8px;
  color: var(--ink);
  font-size: var(--fs-13);
  cursor: pointer;
}

.luyun-select-option.is-active {
  background: var(--action-soft);
}

.luyun-select-option.is-selected {
  font-weight: 700;
}

.luyun-select-option.is-selected .luyun-select-check {
  color: var(--action);
}

.luyun-select-option.is-disabled {
  color: var(--ink-faint);
  cursor: not-allowed;
  opacity: 0.7;
}

.luyun-select-option.is-disabled.is-active {
  background: transparent;
}

.luyun-select-option-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.luyun-select-check {
  flex: none;
  width: 16px;
  height: 16px;
}
</style>
