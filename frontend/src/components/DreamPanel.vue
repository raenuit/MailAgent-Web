<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { categories, memories, type Draft, type MemoryItem } from '../api/memory'

defineProps<{ disabled: boolean; offline?: boolean }>()
const emit = defineEmits<{ refresh: [] }>()
const labels = { add: '新增', replace: '更新', merge: '合并并归档原项', archive: '归档' }
type Item = {
  op: keyof typeof labels; draft: Draft | null; reason: string; originals: MemoryItem[]
  sources: { id: number; kind?: 'turn' | 'style'; time: string; quotes: string[] }[]
}
type Job = {
  id: string; status: string; message: string; completed: number; total: number; count: number; style_count?: number
  calls: number; tokens: number; missing_usage: number; items?: Item[]
}
type Size = { before: number; after: number; limit: number }
const scope = ref('pending')
const job = ref<Job>()
const busy = ref(false)
const error = ref('')
const size = ref<Size>()
const estimateError = ref('')
const checked = ref<boolean[]>([])
const running = computed(() => ['running', 'saving'].includes(job.value?.status ?? ''))
const review = computed(() => job.value?.status === 'review')
const selected = computed(() => (job.value?.items ?? []).flatMap((item, index) =>
  checked.value[index] ? [{ index, draft: item.draft }] : []))
const path = computed(() => '/dreaming/' + job.value?.id + '/')
let poll: number | undefined
let stopped = false
function explain(e: unknown) {
  return e instanceof Error && !(e instanceof TypeError) ? e.message : '连接中断，请刷新核对任务。'
}
async function update(url = '/dreaming', data?: unknown) {
  if (busy.value) return
  window.clearTimeout(poll)
  busy.value = true
  error.value = ''
  try {
    const next = await memories<Job>(data ? 'POST' : 'GET', url, data)
    if (stopped) return
    if (next.status !== 'review' || next.id !== job.value?.id || !review.value) {
      job.value = next
      checked.value = (next.items ?? []).map(() => false)
    }
    if (running.value) poll = window.setTimeout(() => update(), 900)
    if (next.status === 'done') emit('refresh')
  } catch (e) {
    error.value = explain(e)
  } finally {
    busy.value = false
  }
}
function decision() {
  return selected.value.length ? { action: 'confirm', selected: selected.value } : { action: 'ignore', selected: [] }
}
watch(selected, (_, __, cleanup) => {
  size.value = undefined
  estimateError.value = ''
  if (!review.value) return
  let stale = false
  const timer = window.setTimeout(async () => {
    try {
      const result = await memories<Size>('POST', path.value + 'preview', decision())
      if (!stale) size.value = result
    } catch (e) {
      if (!stale) estimateError.value = explain(e)
    }
  }, 250)
  cleanup(() => { stale = true; window.clearTimeout(timer) })
}, { deep: true })
onMounted(() => update())
onUnmounted(() => { stopped = true; window.clearTimeout(poll) })
</script>

<template>
  <section>
    <strong>Dreaming · 整理记忆</strong>
    <p v-if="job?.message" role="status">{{ job.message }}</p>
    <p v-if="job?.status === 'cancelled'">已取消，可重新整理。</p>
    <p v-if="job?.calls && !offline">{{ job.calls }} 次模型调用 · {{ job.tokens }} tokens{{ job.missing_usage ? '（部分用量未返回）' : '' }}</p>
    <p v-if="error" role="alert">{{ error }} <button :disabled="busy" @click="update()">刷新任务</button></p>
    <fieldset :disabled="disabled || busy">
      <template v-if="running">
        <p role="status">{{ job?.status === 'saving' ? '正在保存' : !job?.total && !job?.calls
          ? '正在准备整理资料…' : job?.completed === job?.total
          ? '正在对照已有记忆' : '正在整理 · 已分析 ' + job?.completed + ' / ' + job?.total + ' 批' }}</p>
      </template>
      <template v-else-if="review">
        <p>本批 {{ job?.count }} 轮对话<template v-if="job?.style_count">、{{ job.style_count }} 份写作风格样本</template>。确认后仅保存勾选项，其余忽略。确认或忽略都会将本批对话标为已整理并清理已用风格样本，取消可重试。关闭窗口会丢弃未提交的编辑。</p>
        <p v-if="!job?.items?.length">没有需要修改的记忆。</p>
        <article v-for="(item, i) in job?.items" :key="i">
          <label><input v-model="checked[i]" type="checkbox"/> <b>{{ labels[item.op] }}</b> · {{ item.reason }}</label>
          <p v-for="old in item.originals" :key="old.id">原有 · {{ old.title }}（{{ categories[old.category] }}）<br/>{{ old.content }}</p>
          <p v-for="source in item.sources" :key="(source.kind ?? 'turn') + '-' + source.id">{{ source.kind === 'style' ? '写作风格样本' : '用户原话' }} · {{ new Date(source.time).toLocaleString() }} · #{{ source.id }}<br/>{{ source.quotes.join(' / ') }}</p>
          <template v-if="item.draft">
            <div class="flex gap-2">
              <input v-model="item.draft.title" aria-label="建议标题" maxlength="100" class="min-w-0 grow"/>
              <select v-model="item.draft.category" aria-label="建议分类">
                <option v-for="(name,key) in categories" :key="key" :value="key">{{ name }}</option>
              </select>
            </div>
            <textarea v-model="item.draft.content" rows="3" aria-label="建议内容" maxlength="16384"></textarea>
          </template>
        </article>
      </template>
      <template v-else-if="job && job.status !== 'stale'">
        <p v-if="offline">{{ scope === 'memories' ? '仅整理已有记忆。' : '每次最多整理 60 轮模拟对话。' }}本机模拟，无需联网或付费。确认后才修改记忆。</p>
        <p v-else-if="scope === 'memories'">只将未归档记忆交给当前模型整理，不读取对话。可能产生费用，确认后才修改。</p>
        <p v-else>从当前模型地址下仍有授权的全部邮箱会话中，选取最多 60 轮，并同步归纳已发送且改稿过的 AI 初稿/终稿风格样本（至少 2 份）。可能产生费用，确认后才修改记忆。</p>
        <select v-model="scope" aria-label="整理范围">
          <option value="pending">待整理对话</option>
          <option value="legacy">待整理对话及旧版历史</option>
          <option value="memories">仅整理已有记忆</option>
        </select>
        <p v-if="scope === 'legacy'">旧版历史未记录“忽略记忆”选项，可能包含曾选择忽略的轮次。</p>
        <button class="primary" @click="update('/dreaming/start', { scope })">开始整理</button>
      </template>
      <div :class="{ actions: review }">
        <template v-if="review">
          <p v-if="size">预计容量 {{ size.before }} → {{ size.after }} / {{ size.limit }} 字节
            <b v-if="size.after > size.limit">超限，请缩短内容或减少新增项。</b></p>
          <p v-else-if="estimateError" role="alert">{{ estimateError }}</p>
          <p v-else>正在计算容量…</p>
        </template>
        <div class="flex items-center gap-4 flex-wrap">
          <template v-if="review">
            <button class="primary" :disabled="!selected.length || !size || size.after > size.limit"
              @click="update(path + 'decision', decision())">确认选中项（{{ selected.length }}）</button>
            <button @click="update(path + 'decision', { action: 'ignore', selected: [] })">忽略</button>
          </template>
          <button v-if="review || job?.status === 'running' || job?.status === 'stale'" @click="update(path + 'cancel', {})">取消整理</button>
        </div>
      </div>
    </fieldset>
  </section>
</template>

<style scoped>
section { padding: 14px; margin-bottom: 18px; background: #f0f7f4; border-radius: 12px; overflow-wrap: anywhere; }
article { margin: 10px 0; background: white; border: 1px solid var(--line); border-radius: 9px; padding: 12px; }
p { color: #51665f; white-space: pre-wrap; font-size: 13px; margin: 7px 0; }
[role=alert], p b { color: #a63924; }
select, textarea, input:not([type=checkbox]) { padding: 7px; border: 1px solid #c9d7d1; border-radius: 7px; background: white; }
select { margin-right: 8px; max-width: 100%; }
textarea { margin-top: 6px; width: 100%; resize: vertical; }
input[type=checkbox] { accent-color: var(--accent); }
fieldset { min-width: 0; }
.actions { position: sticky; bottom: 0; background: #f0f7f4; padding: 4px 0 10px; border-top: 1px solid var(--line); }
article { scroll-margin-bottom: 110px; }
@media (max-height: 540px) { .actions { position: static; } }
</style>
