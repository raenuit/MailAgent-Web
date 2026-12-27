<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Search, SlidersHorizontal, X } from '@lucide/vue'
import { emptyQuery, type MailQuery, type EmailPage } from '../api/emails'

const props = defineProps<{ filters: MailQuery, coverage?: EmailPage['coverage'] }>()
const emit = defineEmits<{ apply: [query: MailQuery] }>()
const draft = ref({ ...props.filters })
const expanded = ref(false)
const active = computed(() => Object.values(props.filters).some(Boolean))
const invalid = computed(() => draft.value.end && draft.value.start > draft.value.end)
const checked = computed(() => props.coverage?.reduce((n, c) => n + c.checked, 0))
const missing = computed(() => props.coverage?.reduce((n, c) => n + c.missing, 0))
const summary = computed(() => {
  const { sender, start, end } = props.filters
  return [sender, start || end ? (start || '不限') + ' 至 ' + (end || '不限') : ''].filter(Boolean).join(' · ')
})
watch(() => props.filters, value => { draft.value = { ...value } })
function apply() {
  if (invalid.value) { expanded.value = true; return }
  expanded.value = false
  emit('apply', { ...draft.value, q: draft.value.q.trim(), sender: draft.value.sender.trim() })
}
function clear() {
  draft.value = { ...emptyQuery }
  apply()
}
</script>

<template>
  <form role="search" aria-label="搜索本机邮件" @submit.prevent="apply">
    <div class="flex items-center gap-2">
      <div class="query flex items-center flex-1 min-w-0">
        <button type="submit" class="icon shrink-0" aria-label="搜索邮件" title="搜索邮件"><Search/></button>
        <input v-model="draft.q" maxlength="120" placeholder="搜索主题或正文" aria-label="搜索主题或正文"
          class="flex-1 min-w-0" autocomplete="off"/>
        <button v-if="active || draft.q" class="icon shrink-0" type="button" aria-label="清空搜索和筛选"
          title="清空搜索和筛选" @click="clear"><X/></button>
      </div>
      <button class="toggle flex items-center gap-1" type="button" :class="{ applied: summary }"
        :aria-expanded="expanded" @click="expanded = !expanded"><SlidersHorizontal/>筛选</button>
    </div>
    <div v-if="expanded" class="options grid gap-3">
      <label>发件人<input v-model="draft.sender" maxlength="254" placeholder="姓名或邮箱地址"/></label>
      <div class="grid grid-cols-2 gap-2">
        <label>开始日期<input v-model="draft.start" type="date" min="0002-01-01" max="9998-12-31"/></label>
        <label>结束日期<input v-model="draft.end" type="date" min="0002-01-01" max="9998-12-31"/></label>
      </div>
      <span v-if="invalid" role="alert">结束日期不能早于开始日期</span>
      <div class="flex items-center justify-between">
        <button type="button" class="reset" @click="clear">重置全部</button>
        <button type="submit" class="primary" :disabled="!!invalid">应用筛选</button>
      </div>
    </div>
    <button v-else-if="summary" class="summary block w-full truncate text-left" :title="summary"
      type="button" @click="expanded = true">{{ summary }}</button>
    <details v-if="coverage?.length" class="scope">
      <summary>已查 {{ checked }} 封本地正文<span v-if="missing"> · {{ missing }} 封正文未下载或读取失败</span>
        <span v-if="coverage.some(c => c.status === 'auth_required')"> · 需重新授权</span></summary>
      <p v-for="c in coverage" :key="c.account_id">{{ c.email }} · 已查 {{ c.checked }} 封，缺 {{ c.missing }} 封
        {{ c.status === 'auth_required' ? ' · 需重新授权' : c.status === 'paused' ? ' · 同步暂停' : '' }}</p>
    </details>
  </form>
</template>

<style scoped>
form { padding: 12px 16px; border-bottom: 1px solid var(--line); color: var(--muted); font-size: 13px;
  max-height: 52dvh; overflow: auto; flex-shrink: 0; }
.query, .options input { background: #f5f8f7; border: 1px solid #dfe9e5; border-radius: 9px; }
.query:focus-within, .options input:focus { border-color: var(--accent); box-shadow: 0 0 0 2px #e4f3ed; }
input { outline: none; color: #203833; font-size: 14px; }
.query input { padding-right: 5px; height: 36px; }
.toggle { padding: 9px 6px; border-radius: 8px; }
.toggle:hover, .applied { color: var(--accent); background: #e7f4ee; }
.toggle svg { width: 16px; }
.options { padding: 12px 2px 2px; }
.options input { display: block; width: 100%; min-width: 0; margin-top: 4px; padding: 7px; background: white; }
.options input[type=date] { font-size: 12px; padding: 7px 3px; }
.options label { min-width: 0; }
.primary { padding: 7px 15px; }
.reset, .summary { color: var(--accent); }
.summary, .scope { margin-top: 8px; font-size: 12px; }
summary { cursor: pointer; }
.scope p { overflow-wrap: anywhere; margin-top: 4px; }
.scope span, [role=alert] { color: #995423; }
</style>
