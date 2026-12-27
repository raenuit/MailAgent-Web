<script setup lang="ts">
import { ref } from 'vue'

const props = defineProps<{
  pane: string
  label: string
  width: number
  min: number
  max: number
}>()
const emit = defineEmits<{ resize: [pane: string, width?: number] }>()
const drag = ref<{ id: number, x: number, width: number }>()

function store(width?: number) {
  try {
    const key = 'mailagent.' + props.pane
    if (width === undefined) localStorage.removeItem(key)
    else localStorage.setItem(key, String(width))
  } catch { /* 本地存储不可用时仅保留当前页面布局。 */ }
}

function adjust(width: number, save = false) {
  const next = Math.round(Math.min(props.max, Math.max(props.min, width)))
  emit('resize', props.pane, next)
  if (save) store(next)
}

function start(event: PointerEvent) {
  if (!event.isPrimary || event.button !== 0 || drag.value) return
  const handle = event.currentTarget as HTMLElement
  handle.setPointerCapture(event.pointerId)
  drag.value = { id: event.pointerId, x: event.clientX, width: props.width }
}

function move(event: PointerEvent) {
  const origin = drag.value
  if (origin?.id === event.pointerId) adjust(origin.width + event.clientX - origin.x)
}

function finish(event: PointerEvent) {
  if (drag.value?.id !== event.pointerId) return
  if (props.width !== drag.value.width) store(props.width)
  drag.value = undefined
}

function reset() {
  emit('resize', props.pane)
  store()
}
</script>

<template>
  <div class="divider" :class="{ dragging: drag }" role="separator" tabindex="0"
    aria-orientation="vertical" :aria-label="label + '宽度'" :aria-valuenow="width"
    :aria-valuemin="min" :aria-valuemax="max" :aria-valuetext="width + ' 像素'"
    :title="'拖动调整' + label + '宽度，双击恢复默认'"
    @pointerdown="start" @pointermove="move" @lostpointercapture="finish"
    @dblclick="reset" @keydown.enter.prevent="reset"
    @keydown.left.prevent="adjust(width - 10, true)"
    @keydown.right.prevent="adjust(width + 10, true)"></div>
</template>

<style scoped>
.divider {
  position: relative;
  z-index: 1;
  width: 12px;
  margin-left: -6px;
  cursor: col-resize;
  touch-action: none;
  user-select: none;
  outline: none;
}
.divider::after {
  content: '';
  position: absolute;
  inset: calc(50% - 16px) 5px;
  background: #acc6be;
  border-radius: 4px;
}
.divider:is(:hover, :focus-visible, .dragging)::after {
  inset: 0 4px;
  background: #399781;
}
</style>
