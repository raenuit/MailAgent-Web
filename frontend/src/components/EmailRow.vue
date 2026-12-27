<script setup lang="ts">
import MatchText from './MatchText.vue'
import { Paperclip } from '@lucide/vue'
defineEmits<{ click: [], files: [] }>()
import { computed } from 'vue'
import type { Message } from '../api/emails'

const props = defineProps<{ item: Message, active: boolean, keyword: string }>()
const name = computed(() => props.item.sender?.split('<')[0].trim() || props.item.sender || '未知发件人')
const date = computed(() => new Date(props.item.received_at))
const stamp = computed(() => {
  const now = new Date()
  const d = date.value
  if (now.toDateString() === d.toDateString())
    return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  return d.toLocaleDateString('zh-CN', {
    year: now.getFullYear() === d.getFullYear() ? undefined : 'numeric', month: 'short', day: 'numeric'
  })
})
</script>

<template>
  <div class="relative">
  <button @click="$emit('click')" class="row flex w-full text-left gap-3" :aria-pressed="active">
    <span class="avatar" :class="'tone-' + name.charCodeAt(0) % 5">{{ Array.from(name)[0] }}</span>
    <span class="min-w-0 flex-1">
      <span class="flex items-center justify-between gap-2">
        <strong class="truncate">{{ name }}</strong>
        <time :datetime="item.received_at" :title="date.toLocaleString('zh-CN')">{{ stamp }}</time>
      </span>
      <span class="block truncate subject"><MatchText :text="item.subject || '（无主题）'" :keyword="keyword"/></span>
      <span v-if="item.snippet" class="block truncate text-[13px] muted mb-1"><MatchText :text="item.snippet" :keyword="keyword"/></span>
      <small class="block truncate" :class="{ 'pr-16': item.attachment_count }">{{ item.account_email }}</small>
    </span>
  </button>
  <button v-if="item.attachment_count" class="clip" :aria-label="'查看 ' + item.attachment_count + ' 个附件'"
    title="查看附件" @click.stop="$emit('files')"><Paperclip/>{{ item.attachment_count }}</button>
  </div>
</template>
<style scoped>
.clip { position:absolute; right:16px; bottom:12px; display:flex; align-items:center; gap:4px;
  padding:4px 8px; color:var(--accent); font-size:12px; border-radius:8px; background:#e6f3ee; }
.clip:hover { background:#cbe8db; }
.clip .lucide { width:15px; height:15px; }
</style>
