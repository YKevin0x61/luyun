<script setup>
/**
 * 图片字段的渲染器（自定义消息的「图片」）。
 *
 * 值只存一个 **image_id**（32 位十六进制），图片本身在上传时就落盘到
 * `DATABASE_DIR/wecom-push-images`，发送时后端按 id 读盘再压到企微的 2 MB 以内。
 * 所以表单里没有 base64、没有 data URL —— 任务保存的只是一句「发哪张图」，
 * 十几条任务也不会把 `params_json` 撑爆。
 *
 * 上传走 `POST /api/wecom-push/images`：10 MB 以内收下，压到 2 MB 以内再落盘，
 * 回来的是 `{ image_id, byte_length }`。压缩在后端做（用 PIL，长边 1600 + 质量阶梯），
 * 前端只负责把文件递过去 —— 两处都压会让画质多掉一轮。
 */
import { computed, ref } from 'vue'
import { rendererProps, useJsonFormsControl } from '@jsonforms/vue'
import { ControlWrapper, useVanillaControl } from '@jsonforms/vue-vanilla'

import { api } from '../../api/client'

const props = defineProps({ ...rendererProps() })

const vanilla = useVanillaControl(useJsonFormsControl(props))
const control = vanilla.control
const controlWrapper = vanilla.controlWrapper
const appliedOptions = vanilla.appliedOptions
const styles = vanilla.styles
// 自己管聚焦：与 PushSelectControl 同一个理由（vanilla 的 isFocused 只认它自己那套子控件）。
const isFocused = ref(false)

const uploading = ref(false)
const localError = ref('')
const uploadedBytes = ref(0)
const fileName = ref('')
const fileInput = ref(null)

const imageId = computed(() => String((control.value && control.value.data) || ''))
const enabled = computed(() => !control.value || control.value.enabled !== false)
/** 同一个 id 反复请求由浏览器缓存（后端给了 private, max-age=86400）。 */
const imageUrl = computed(() => (imageId.value ? `/api/wecom-push/images/${imageId.value}` : ''))
const sizeLabel = computed(() => {
  const bytes = uploadedBytes.value
  if (!bytes) return ''
  return bytes >= 1024 * 1024
    ? `${(bytes / 1024 / 1024).toFixed(1)} MB`
    : `${Math.max(1, Math.round(bytes / 1024))} KB`
})

function pickFile() {
  localError.value = ''
  if (fileInput.value) fileInput.value.click()
}

/** 回写 image_id：与其它控件一样合成一个 `target.value` 事件，vanilla 的 onChange 只认这个。 */
function setImageId(value) {
  vanilla.onChange({ target: { value } })
}

async function onFileChange(event) {
  const file = (event.target.files && event.target.files[0]) || null
  // 清掉 input 的值：同一张图删了再选一次时，change 也要能触发。
  if (event.target) event.target.value = ''
  if (!file) return
  uploading.value = true
  localError.value = ''
  try {
    const form = new FormData()
    form.append('file', file)
    const data = await api.upload('/api/wecom-push/images', form)
    uploadedBytes.value = Number(data && data.byte_length) || 0
    fileName.value = file.name || ''
    setImageId(String((data && data.image_id) || ''))
  } catch (err) {
    localError.value = err && err.message ? err.message : '图片上传失败'
  } finally {
    uploading.value = false
  }
}

function clearImage() {
  localError.value = ''
  uploadedBytes.value = 0
  fileName.value = ''
  setImageId('')
}
</script>

<template>
  <ControlWrapper
    v-bind="controlWrapper"
    :styles="styles"
    :is-focused="isFocused"
    :applied-options="appliedOptions"
  >
    <div class="wp-image-field">
      <input
        ref="fileInput"
        type="file"
        accept="image/*"
        class="wp-image-field__input"
        :aria-label="control.label || '图片'"
        @change="onFileChange"
      />
      <template v-if="imageId">
        <div class="wp-image-field__preview">
          <img :src="imageUrl" :alt="fileName || '已选图片'" />
        </div>
        <div class="wp-image-field__meta">
          <span v-if="sizeLabel">发送大小 {{ sizeLabel }}（已压到 2 MB 以内）</span>
          <span v-else>发送前会自动压到 2 MB 以内</span>
          <div class="wp-image-field__actions">
            <button class="btn btn-sm" type="button" :disabled="!enabled || uploading" @click="pickFile">
              {{ uploading ? '上传中…' : '换一张' }}
            </button>
            <button class="btn btn-sm" type="button" :disabled="!enabled || uploading" @click="clearImage">删除</button>
          </div>
        </div>
      </template>
      <template v-else>
        <button class="btn btn-sm" type="button" :disabled="!enabled || uploading" @click="pickFile">
          {{ uploading ? '上传中…' : '选择图片' }}
        </button>
        <span class="wp-image-field__hint">JPG / PNG / WebP 等，最大 10 MB；超过 2 MB 的会自动压缩后发送。</span>
      </template>
      <div v-if="localError" class="wp-image-field__error" role="alert">{{ localError }}</div>
    </div>
  </ControlWrapper>
</template>

<style scoped>
.wp-image-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  align-items: flex-start;
}
/* 原生 file 控件只当触发口用：真正的按钮是下面那个自绘的（主题里不用浏览器原生控件）。 */
.wp-image-field__input {
  display: none;
}
.wp-image-field__preview {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 4px;
  background: var(--surface-2, transparent);
  max-width: 100%;
}
.wp-image-field__preview img {
  display: block;
  max-width: 100%;
  max-height: 160px;
  object-fit: contain;
  border-radius: 4px;
}
.wp-image-field__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  color: var(--text-dim);
  font-size: var(--fs-12);
}
.wp-image-field__actions {
  display: flex;
  gap: 6px;
}
.wp-image-field__hint {
  color: var(--text-dim);
  font-size: var(--fs-12);
}
.wp-image-field__error {
  color: var(--red);
  font-size: var(--fs-12);
}
</style>
