<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import MatchText from './MatchText.vue'
import MailFiles from './MailFiles.vue'
import MailSummary from './MailSummary.vue'
import { getEmail, type EmailDetail, type Message } from '../api/emails'

const props = defineProps<{ message: Message, revision: number, keyword: string, allowAi: boolean, practice?: boolean }>()
defineEmits<{ refresh: [], settings: [] }>()
const detail = ref<EmailDetail>()
const error = ref<'gone' | 'unavailable'>()
const reasons = {
  too_large: '正文部分超过 8 MiB，未保存正文。',
  missing: '邮箱服务器上已找不到这封邮件。',
  parse_error: '无法解析这封邮件的正文。',
}

// 父组件按邮件 ID 重建阅读窗格，每封邮件有独立的请求和显示状态。
let pending: AbortController | undefined
async function read() {
  pending?.abort()
  const revision = props.revision
  const request = pending = new AbortController()
  const timer = setTimeout(() => request.abort(), 10000)
  error.value = undefined
  detail.value = undefined
  try {
    const result = await getEmail(props.message.id, request.signal)
    if (result.id !== props.message.id) throw new Error('邮件编号不匹配')
    if (pending !== request) return
    if (result.body_status === 'pending' && revision !== props.revision) {
      void read()
      return
    }
    detail.value = result
  } catch (e) {
    if (pending === request) {
      error.value = e instanceof Error && e.message === '404' ? 'gone' : 'unavailable'
    }
  } finally {
    clearTimeout(timer)
    if (pending === request) pending = undefined
  }
}

watch([() => props.revision, () => props.message.attachment_count], () => {
  if (detail.value && (detail.value.body_status === 'pending' || detail.value.attachment_count !== props.message.attachment_count)) read()
})
onMounted(read)
onBeforeUnmount(() => {
  pending?.abort()
  pending = undefined
})
</script>

<template>
  <article class="flex-1 overflow-auto" :aria-label="message.subject || '（无主题）'">
    <div class="letter">
      <h2><MatchText :text="message.subject || '（无主题）'" :keyword="keyword"/></h2>
      <dl class="grid gap-2">
        <dt>发件人</dt><dd>{{ message.sender || '未知发件人' }}</dd>
        <template v-if="detail">
          <dt>收件人</dt><dd>{{ detail.recipients.join('、') || '未注明' }}</dd>
        </template>
        <dt>所属邮箱</dt><dd>{{ message.account_email }}</dd>
        <dt>收件时间</dt>
        <dd><time :datetime="message.received_at">{{ new Date(message.received_at).toLocaleString('zh-CN') }}</time></dd>
      </dl>
      <MailSummary v-if="allowAi && detail?.body_status === 'ready' && detail.body_text?.trim()"
        :practice="practice" :email-id="message.id" @settings="$emit('settings')"/>
      <MailFiles v-if="detail?.attachment_count || message.attachment_count" :id="message.id"/>
      <div v-if="detail?.body_status === 'ready'" class="body" dir="auto"><MatchText :text="detail.body_text || ''" :keyword="keyword"/></div>
      <div v-else role="status" class="muted">
        <template v-if="error === 'gone'">
          <p>这封邮件已移除或失效。</p>
          <button class="retry" @click="$emit('refresh')">刷新收件箱</button>
        </template>
        <template v-else-if="error">
          <p>无法读取邮件，请检查本机服务是否运行。</p>
          <button class="retry" @click="read">重新读取</button>
        </template>
        <p v-else-if="!detail">正在读取本地正文…</p>
        <p v-else-if="detail.body_status === 'empty'">这封邮件没有可读文本。</p>
        <template v-else-if="detail.body_status === 'pending'">
          <p>正文尚未下载到本机。</p>
          <button class="retry" @click="read">重新检查本地正文</button>
        </template>
        <p v-else>{{ detail.body_error ? reasons[detail.body_error] : '正文下载失败。' }}</p>
      </div>
    </div>
  </article>
</template>

<style scoped>
article { background: #fff; container-type: inline-size; overflow-wrap: anywhere; }
.letter { max-width: 820px; margin: auto; padding: clamp(20px, 6cqw, 48px); }
h2 { font-size: 22px; font-weight: 650; line-height: 1.45; }
dl { grid-template-columns: max-content minmax(0, 1fr); column-gap: 18px; font-size: 13px;
  margin: 20px 0 25px; padding-bottom: 22px; border-bottom: 1px solid var(--line); }
time { font: inherit; color: inherit; white-space: normal; }
.body { white-space: pre-wrap; font-size: 16px; line-height: 1.85; color: #253532; }
</style>
