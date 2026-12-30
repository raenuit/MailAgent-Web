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

const QUOTE_PAIRS: readonly (readonly [string, string])[] = [
  ['「', '」'],
  ['『', '』'],
  ['“', '”'],
  ['"', '"'],
  ['《', '》'],
  ["'", "'"],
]
const EMPTY_SUBJECT_MARKERS = ['（无主题）', '(无主题)', '(no subject)', '（no subject）'] as const
const EMPTY_SUBJECT_ALIASES = new Set(['', '无主题', 'no subject', ...EMPTY_SUBJECT_MARKERS])

function expandWrappingQuotes(content: string, start: number, end: number): { start: number, end: number } {
  if (start > 0 && end < content.length) {
    const before = content[start - 1]
    const after = content[end]
    if (QUOTE_PAIRS.some(([open, close]) => before === open && after === close)) {
      return { start: start - 1, end: end + 1 }
    }
  }
  return { start, end }
}

const segments = computed<Segment[]>(() => {
  const content = props.text || ''
  const rawSources = props.sources ?? []
  if (!content || !rawSources.length) {
    return [{ kind: 'text', value: content }]
  }

  // 分三级匹配，既不丢掉短主题/无主题邮件，又避免正文里的「你好」「hi」误挂图标：
  // 1) >=4 字符：直接子串匹配（按长度降序；若被成对引号包裹则把图标放到右引号后）
  // 2) 1~3 字符：仅匹配成对引号包裹的写法（如「ji」「测试」），图标放在右引号后
  // 3) 空/无主题别名（兼容半角 (无主题) 与全角 （无主题））：统一匹配占位标记
  const longBySubject = new Map<string, EmailSource[]>()
  const shortBySubject = new Map<string, EmailSource[]>()
  const emptyPool: EmailSource[] = []

  const pushBucket = (map: Map<string, EmailSource[]>, key: string, src: EmailSource) => {
    const bucket = map.get(key)
    if (bucket) bucket.push(src)
    else map.set(key, [src])
  }

  for (const src of rawSources) {
    const subj = (src.subject || '').trim()
    const key = subj.toLowerCase()
    if (EMPTY_SUBJECT_ALIASES.has(key)) {
      emptyPool.push(src)
    } else if (subj.length >= 4) {
      pushBucket(longBySubject, key, src)
    } else {
      pushBucket(shortBySubject, key, src)
    }
  }
  if (!longBySubject.size && !shortBySubject.size && !emptyPool.length) {
    return [{ kind: 'text', value: content }]
  }

  const lower = content.toLowerCase()
  const taken: { start: number, end: number }[] = []
  const hits: { end: number, source: EmailSource }[] = []
  const used = new Set<EmailSource>()

  const overlaps = (start: number, end: number) =>
    taken.some(span => start < span.end && end > span.start)

  const recordMatch = (pool: EmailSource[], start: number, end: number): boolean => {
    if (overlaps(start, end)) return false
    const remaining = pool.filter(s => !used.has(s))
    if (!remaining.length) return false
    const chosen = pickSource(remaining, lineAround(content, start))
    used.add(chosen)
    taken.push({ start, end })
    hits.push({ end, source: chosen })
    return true
  }

  const scanTokens = (tokens: readonly string[], pool: EmailSource[], snapQuotes = false) => {
    const positions: { start: number, end: number }[] = []
    for (const token of tokens) {
      let from = 0
      while (from < lower.length) {
        const idx = lower.indexOf(token, from)
        if (idx === -1) break
        const span = snapQuotes
          ? expandWrappingQuotes(content, idx, idx + token.length)
          : { start: idx, end: idx + token.length }
        positions.push(span)
        from = idx + 1
      }
    }
    positions.sort((a, b) => a.start - b.start)
    for (const pos of positions) {
      if (used.size >= rawSources.length) break
      recordMatch(pool, pos.start, pos.end)
    }
  }

  for (const key of [...longBySubject.keys()].sort((a, b) => b.length - a.length)) {
    scanTokens([key], longBySubject.get(key) ?? [], true)
  }
  for (const key of [...shortBySubject.keys()].sort((a, b) => b.length - a.length)) {
    scanTokens(QUOTE_PAIRS.map(([open, close]) => `${open}${key}${close}`), shortBySubject.get(key) ?? [])
  }
  if (emptyPool.length) {
    scanTokens(EMPTY_SUBJECT_MARKERS, emptyPool)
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
  const parts = [src.subject || '（无主题）']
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
