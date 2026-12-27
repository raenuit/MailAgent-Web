<script setup lang="ts">
import { computed } from 'vue'
import type { UsageReport, Phase } from '../api/chat'

const props = defineProps<{ usage: UsageReport, interrupted?: boolean }>()
const labels = { main: '主问答', body: '正文核实', compression: '会话压缩' }
const phases: Phase[] = ['main', 'body', 'compression']
const breakdown = computed(() => phases.flatMap(key => {
  const group = props.usage.groups?.[key]
  return group ? [{ key, ...group }] : []
}))
const total = computed(() => props.usage.totals)
const known = computed(() => props.usage.calls.filter(Boolean).length)
const format = (n?: number | null) => n == null ? '—' : n.toLocaleString('zh-CN')
const rate = computed(() => {
  const t = total.value
  if (!t?.input || t.hit == null) return ''
  return (t.hit / t.input * 100).toFixed(1) + '%'
})
</script>

<template>
  <div v-if="breakdown.length" class="usage">
    <strong>{{ usage.calls.length }} 次模型请求</strong>
    · 主问答 {{ usage.groups?.main?.count ?? 0 }}
    · 批量 {{ (usage.groups?.body?.count ?? 0) }}
    · 压缩 {{ usage.groups?.compression?.count ?? 0 }}
    <div class="scroll"><table>
      <thead><tr><th>阶段</th><th>次数</th><th>输入</th><th>命中</th><th>未命中</th><th>输出</th></tr></thead>
      <tbody><tr v-for="row in breakdown" :key="row.key">
        <td>{{ labels[row.key] }}{{ row.unknown ? '（' + row.unknown + ' 次未知）' : '' }}</td>
        <td>{{ row.count }}</td><td>{{ format(row.totals?.input) }}</td><td>{{ format(row.totals?.hit) }}</td>
        <td>{{ format(row.totals?.miss) }}</td><td>{{ format(row.totals?.output) }}</td>
      </tr></tbody>
    </table></div>
  </div>
  <details v-if="total" class="usage">
    <summary>
      <strong>Token {{ interrupted || known < usage.calls.length ? '已知小计' : '合计' }} {{ format(total.input + total.output) }}</strong>
      <span>输入 {{ format(total.input) }} · 输出 {{ format(total.output) }}</span>
      <span v-if="rate">缓存命中率 {{ rate }}</span>
    </summary>
    <p v-if="interrupted || known < usage.calls.length">只统计收到用量的 {{ known }} 次请求，实际计费可能更高。</p>
    <p v-if="total.hit == null">模型未提供完整的缓存明细。</p>
    <p v-else>输入中命中 {{ format(total.hit) }} · 未命中 {{ format(total.miss) }}</p>
    <div class="scroll">
      <table>
        <thead><tr><th>请求</th><th>输入</th><th>命中</th><th>未命中</th><th>输出</th></tr></thead>
        <tbody>
          <tr v-for="(call, i) in usage.calls" :key="i">
            <td>{{ usage.phases?.[i] ? (i + 1) + ' · ' + labels[usage.phases[i]] : i < (usage.compression_calls ?? 0) ? '会话压缩' : '第 ' + (i + 1 - (usage.compression_calls ?? 0)) + ' 次' }}</td><td>{{ format(call?.input) }}</td><td>{{ format(call?.hit) }}</td>
            <td>{{ format(call?.miss) }}</td><td>{{ format(call?.output) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </details>
  <p v-else class="usage">本次未收到 Token 用量数据。</p>
</template>

<style scoped>
.usage { margin: 10px 0; padding: 10px 12px; color: var(--muted); font-size: 13px; line-height: 1.8;
  border: 1px solid var(--line); border-radius: 10px; font-variant-numeric: tabular-nums; }
summary { cursor: pointer; color: var(--accent); }
summary span { display: inline-block; margin-left: 10px; color: var(--muted); }
p { margin-top: 6px; }
.scroll { overflow: auto; }
table { width: 100%; margin-top: 6px; white-space: nowrap; }
th, td { padding: 4px; text-align: right; border-top: 1px solid var(--line); }
th:first-child, td:first-child { text-align: left; }
</style>
