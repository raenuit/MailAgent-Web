<script setup lang="ts">
import { ChevronRight } from '@lucide/vue'
import type { Source } from '../api/chat'

defineProps<{ cards: (Source | null)[], disabled: boolean }>()
defineEmits<{ open: [source: Source], pin: [ordinal: number, source: Source] }>()
</script>

<template>
  <section v-if="cards.length" class="cards">
    <h3>回答引用的邮件</h3>
    <div v-for="(card, i) in cards" :key="i" class="card">
      <span>{{ i + 1 }}</span>
      <template v-if="card">
        <button class="mail" @click="$emit('open', card)">
          <span class="truncate">{{ card.subject }}<small class="block truncate muted">{{ card.sender }}</small></span>
          <ChevronRight class="shrink-0"/>
        </button>
        <button class="pin" :disabled="disabled" @click="$emit('pin', i + 1, card)">追问</button>
      </template>
      <span v-else class="muted">原邮件已失效</span>
    </div>
  </section>
</template>

<style scoped>
.cards { margin: 14px 0; font-size: 14px; }
h3 { font-weight: 600; margin-bottom: 6px; }
.card, .mail { display: flex; align-items: center; gap: 10px; min-width: 0; }
.card { padding: 9px 0; border-bottom: 1px solid var(--line); }
.card > span:first-child, .pin { background: #e4f4ed; color: var(--accent); border-radius: 8px;
  padding: 4px 8px; font-size: 13px; flex-shrink: 0; }
.mail { flex: 1; justify-content: space-between; text-align: left; }
.mail:hover, .pin:hover { color: var(--accent); text-decoration: underline; }
</style>
