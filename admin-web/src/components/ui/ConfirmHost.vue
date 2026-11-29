<script setup>
import ConfirmDialog from '../admin/ConfirmDialog.vue'
import { useConfirm } from '../../composables/useConfirm'

const { state, settle } = useConfirm()

function onConfirm(payload) {
  settle(state.prompt ? payload : true)
}
function onCancel() {
  settle(state.prompt ? null : false)
}
</script>

<template>
  <ConfirmDialog
    v-if="state.open"
    :title="state.title"
    :message="state.message"
    :confirm-label="state.confirmLabel"
    :cancel-label="state.cancelLabel"
    :danger="state.danger"
    :prompt="state.prompt"
    @confirm="onConfirm"
    @cancel="onCancel"
  />
</template>
