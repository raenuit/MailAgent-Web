<script setup lang="ts">
import { computed } from 'vue'
import { Mail } from '@lucide/vue'
import type { EmailSource } from '../api/chat'

const props = defineProps<{
  text: string
  sources?: EmailSource[]
}>()

const emit = defineEmits<{ open: [source: EmailSource] }>()

type Segment =
  | { kind: 'text', value: string }
  | { kind: 'icon', source: EmailSource }

function pickSource(candidates: EmailSource[], line: string): EmailSource {
  if (candidates.length === 1) return candidates[0]
  const lineHit = candidates.find(src => {
    if (!src.date) return false
    const full = src.date.slice(0, 10)
    const short = src.date.slice(5, 10)
    return (full.length === 10 && line.includes(full)) || (short.length === 5 && line.includes(short))
  })
  return lineHit ?? candidates[0]
}

function lineAround(text: string, pos: number): string {
  const start = text.lastIndexOf('\n', pos)
  const end = text.indexOf('\n', pos)
  return text.slice(start === -1 ? 0 : start + 1, end === -1 ? text.length : end)
}

const segments = computed<Segment[]>(() => {
  const content = props.text || ''
  const rawSources = props.sources ?? []
  if (!content || !rawSources.length) {
    return [{ kind: 'text', value: content }]
  }

  // 过滤极短主题（避免 "Re" 之类误挂），按主题长度降序匹配以优先命中完整标题。
  const bySubject = new Map<string, EmailSource[]>()
  for (const src of rawSources) {
    const subj = (src.subject || '').trim()
    if (subj.length < 4) continue
    const key = subj.toLowerCase()
    const bucket = bySubject.get(key)
    if (bucket) bucket.push(src)
    else bySubject.set(key, [src])
  }
  if (!bySubject.size) return [{ kind: 'text', value: content }]

  const lower = content.toLowerCase()
  const subjects = [...bySubject.keys()].sort((a, b) => b.length - a.length)
  const taken: { start: number, end: number }[] = []
  const hits: { end: number, source: EmailSource }[] = []
  const used = new Set<EmailSource>()

  const overlaps = (start: number, end: number) =>
    taken.some(span => start < span.end && end > span.start)

  for (const key of subjects) {
    const pool = bySubject.get(key) ?? []
    let from = 0
    while (from < lower.length && used.size < rawSources.length) {
      const idx = lower.indexOf(key, from)
      if (idx === -1) break
      const end = idx + key.length
      from = idx + 1
      if (overlaps(idx, end)) continue
      const remaining = pool.filter(s => !used.has(s))
      if (!remaining.length) break
      const chosen = pickSource(remaining, lineAround(content, idx))
      used.add(chosen)
      taken.push({ start: idx, end })
      hits.push({ end, source: chosen })
    }
  }

  if (!hits.length) return [{ kind: 'text', value: content }]
  hits.sort((a, b) => a.end - b.end)

  const out: Segment[] = []
  let cursor = 0
  for (const hit of hits) {
    if (hit.end > cursor) {
      out.push({ kind: 'text', value: content.slice(cursor, hit.end) })
    }
    out.push({ kind: 'icon', source: hit.source })
    cursor = hit.end
  }
  if (cursor < content.length) {
    out.push({ kind: 'text', value: content.slice(cursor) })
  }
  return out
})

function tooltip(src: EmailSource): string {
  const parts = [src.subject]
  if (src.sender) parts.push(src.sender)
  if (src.date) parts.push(src.date.slice(0, 10))
  return '点击查看原信：' + parts.join(' · ')
}
</script>

<template>
  <p class="answer">
    <template v-for="(seg, idx) in segments" :key="idx">
      <template v-if="seg.kind === 'text'">{{ seg.value }}</template>
      <button
        v-else
        type="button"
        class="mail-chip"
        :title="tooltip(seg.source)"
        :aria-label="tooltip(seg.source)"
        @click="emit('open', seg.source)"
      >
        <Mail :size="13"/>
      </button>
    </template>
  </p>
</template>

<style scoped>
.answer { white-space: pre-wrap; line-height: 1.8; margin: 18px 0; font-size: 15px; }
.mail-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  vertical-align: -2px;
  margin: 0 3px;
  padding: 2px 5px;
  border-radius: 6px;
  border: 1px solid #b9ddd0;
  background: #eaf6f1;
  color: var(--accent);
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}
.mail-chip:hover { background: #d5efe5; border-color: var(--accent); }
</style>
