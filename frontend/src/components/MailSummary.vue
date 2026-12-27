<script setup lang="ts">
import TokenUsage from './TokenUsage.vue'
import type { UsageReport } from '../api/chat'
import { onBeforeUnmount, ref } from 'vue'
import { LoaderCircle, RefreshCw, Sparkles, X } from '@lucide/vue'

const props = defineProps<{ emailId: number, practice?: boolean }>()
defineEmits<{ settings: [] }>()
const busy = ref(false)
const summary = ref('')
const usage = ref<UsageReport>()
const truncated = ref(false)
const error = ref('')
const setupNeeded = ref(false)
const controller = new AbortController()
onBeforeUnmount(() => controller.abort())

function reset() {
  summary.value = ''
  usage.value = undefined
  truncated.value = false
  error.value = ''
  setupNeeded.value = false
}

async function generate() {
  if (busy.value) return
  busy.value = true
  reset()
  try {
    const response = await fetch('/api/assistant/summary', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
      body: JSON.stringify({ email_id: props.emailId }),
      signal: controller.signal,
    })
    const data = await response.json()
    if (controller.signal.aborted) return
    if (!response.ok) {
      setupNeeded.value = [403, 422, 502].includes(response.status)
      error.value = typeof data.detail === 'string' ? data.detail : '生成失败，请稍后重试'
      return
    }
    if (data.email_id !== props.emailId || !data.summary) throw new Error()
    summary.value = data.summary
    usage.value = data.usage
    truncated.value = data.truncated
  } catch {
    if (!controller.signal.aborted) error.value = '未能获取摘要，请检查本机服务'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="summary" :class="{ expanded: busy || summary || error }" aria-label="AI 邮件摘要">
    <div class="flex items-center gap-2 flex-wrap">
      <button class="generate inline-flex items-center gap-2" type="button" :disabled="busy" @click="generate">
        <LoaderCircle v-if="busy" class="animate-spin"/><RefreshCw v-else-if="summary"/><Sparkles v-else/>
        {{ busy ? '正在生成摘要…' : summary ? '重新生成摘要' : error ? '重试摘要' : 'AI 摘要' }}
      </button>
      <small v-if="!busy && !summary && !error">{{ practice ? '离线模拟 · 仅摘录本地正文' : '仅发送主题和正文，可能产生费用' }}</small>
      <button v-if="!busy && (summary || error)" type="button" class="icon ml-auto" aria-label="关闭摘要" @click="reset"><X/></button>
    </div>
    <div aria-live="polite">
      <p v-if="error" class="error">{{ error }}
        <button v-if="setupNeeded" class="underline" @click="$emit('settings')">AI 模型设置</button>
      </p>
      <template v-if="summary">
        <p class="result" dir="auto">{{ summary }}</p>
        <TokenUsage v-if="usage" :usage="usage"/>
        <small v-else-if="!practice">本次未收到 Token 用量数据。</small>
        <small>{{ truncated ? '原文过长，仅总结了截取的部分。' : '' }}{{ practice ? '练习数据，仅供体验。' : 'AI 生成，重要信息请核对原文。' }}</small>
      </template>
    </div>
  </section>
</template>

<style scoped>
.summary { margin-bottom: 20px; }
.expanded { padding: 14px 16px; border: 1px solid #d4e7df; border-radius: 12px; background: #f5faf7; }
.generate { color: var(--accent); font-weight: 600; padding: 7px 12px; border-radius: 8px; background: #e3f4ed; }
.generate:hover:enabled { background: #d6ede5; }
small { color: var(--muted); font-size: 12px; }
.result { white-space: pre-wrap; line-height: 1.75; margin: 10px 0; }
.error { margin-top: 8px; color: #993b29; }
</style>
