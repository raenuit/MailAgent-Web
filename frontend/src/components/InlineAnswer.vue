<script setup lang="ts">
import { Mail, MessageCircle } from '@lucide/vue'
import type { Source } from '../api/chat'

const props = defineProps<{
  parts: (string | number)[], cards: (Source | null)[], canPin: boolean
}>()
defineEmits<{ open: [source: Source], pin: [ordinal: number, source: Source] }>()
function card(ordinal: number) {
  return props.cards[ordinal - 1]
}
function title(source: Source) {
  return [source.subject || '无主题', source.sender].filter(Boolean).join(' · ')
}
</script>

<template>
  <template v-for="(part, index) in parts" :key="index">
    <template v-if="typeof part === 'string'">{{ part }}</template>
    <span v-else-if="part === -1" class="tag muted">核对原信…</span>
    <span v-else-if="part > 0 && card(part)" class="tag">
      <button type="button" :title="title(card(part)!)" :aria-label="'打开原信 ' + title(card(part)!)"
        @click="$emit('open', card(part)!)">
        <Mail :size="13" aria-hidden="true"/><span>{{ card(part)!.subject || '原信' }}</span>
      </button>
      <button v-if="canPin" type="button" class="pin" title="追问这封邮件"
        :aria-label="'追问原信 ' + title(card(part)!)" @click="$emit('pin', part, card(part)!)">
        <MessageCircle :size="13" aria-hidden="true"/>
      </button>
    </span>
    <span v-else class="tag muted">原信不可用</span>
  </template>
</template>

<style scoped>
.tag { display: inline-flex; vertical-align: middle; align-items: center; max-width: min(20em, 95%);
  background: #e4f4ed; color: var(--accent); border-radius: 9px; margin: 2px 3px; font-size: 12px;
  line-height: 1.5; white-space: nowrap; }
.tag button { display: inline-flex; min-width: 0; padding: 4px 8px; gap: 5px; align-items: center; }
.tag button:hover { text-decoration: underline; background: #cfece1; border-radius: inherit; }
.tag button span { overflow: hidden; text-overflow: ellipsis; }
.tag :deep(svg) { flex-shrink: 0; }
.tag .pin { flex-shrink: 0; border-left: 1px solid #bfdfd3; }
.tag.muted { padding: 3px 7px; background: #f0f3f2; color: #526861; }
</style>
