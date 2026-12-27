<script setup lang="ts">
import { ref, watch } from 'vue'
import { Paperclip } from '@lucide/vue'
import { files, type Attachment } from '../api/files'
import FileCard from './FileCard.vue'

const props = defineProps<{ id: number }>()
const items = ref<Attachment[]>([])
const failed = ref(false)
const retry = ref(0)
watch([() => props.id, retry], async (_, __, cleanup) => {
  const request = new AbortController()
  cleanup(() => request.abort())
  failed.value = false
  items.value = []
  try {
    const result = await files(request.signal, 1, '', props.id)
    if (!request.signal.aborted) items.value = result.items
  } catch { if (!request.signal.aborted) failed.value = true }
}, { immediate: true })
</script>

<template>
  <div class="grid gap-2 mb-5">
    <strong class="flex items-center gap-2"><Paperclip/>附件 {{ items.length || '' }}</strong>
    <button v-if="failed" class="retry" @click="retry++">加载失败，点击重试</button>
    <span v-else-if="!items.length" class="muted">暂无可用附件</span>
    <FileCard v-for="file in items" :key="file.id" :file="file"/>
  </div>
</template>
