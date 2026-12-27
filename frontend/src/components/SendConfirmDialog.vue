<script setup lang="ts">
import { onMounted, ref } from 'vue'
import type { SavedDraft } from '../api/drafts'

const props = defineProps<{ draft: SavedDraft }>()
const emit = defineEmits<{ close: [], sent: [] }>()
const dialog = ref<HTMLDialogElement>()
const error = ref('')
const sending = ref(false)
const accepted = ref(false)
const checkedUnknown = ref(false)
const canQuery = ref(false)
const unknown = '发送状态未知，请先核对 QQ 邮箱已发送记录，切勿重复提交。'
class Rejected extends Error {}
type Preview = {
  previous?: Result; token: string; idempotency_key: string
  review: { sender: string; version: number; content: SavedDraft['content']; original_id: number | null; in_reply_to: string | null }
}
const preview = ref<Preview>()
async function post<T>(path: string, data: unknown): Promise<T> {
  const response = await fetch('/api/drafts/' + props.draft.id + '/' + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
    body: JSON.stringify(data),
  })
  const result = await response.json()
  if (response.status >= 500) throw new TypeError()
  if (!response.ok) throw new Rejected(result.detail?.message || '请重新打开草稿核对。')
  return result
}
type Result = { status: string; message?: string }
function show(result: Result) {
  accepted.value = result.status === 'accepted'
  canQuery.value = result.status === 'sending'
  error.value = accepted.value ? '' : result.message || '正在发送，请勿重复提交。'
}
async function query() {
  if (!preview.value) return
  try {
    const response = await fetch('/api/send-attempts/' + preview.value.idempotency_key)
    if (!response.ok) throw new Error()
    show(await response.json())
  } catch {
    canQuery.value = true
    error.value = unknown
  }
}
async function send() {
  if (sending.value || !preview.value || accepted.value || error.value) return
  sending.value = true
  const { token, idempotency_key } = preview.value
  try {
    show(await post<Result>('send', { token, idempotency_key, checked_unknown: checkedUnknown.value }))
  } catch (e) {
    if (e instanceof Rejected) error.value = e.message
    else await query()
  } finally {
    sending.value = false
  }
}
function close() {
  if (!sending.value) accepted.value ? emit('sent') : emit('close')
}
onMounted(async () => {
  dialog.value?.showModal()
  const { version, email_account_id } = props.draft
  if (!email_account_id) { error.value = '请先选择发件邮箱。'; return }
  try {
    preview.value = await post<Preview>('send-preview', { account_id: email_account_id, expected_version: version })
  } catch (e) {
    error.value = e instanceof TypeError ? '无法连接，请返回重试。' : (e as Error).message
  }
})
</script>

<template>
  <dialog ref="dialog" aria-labelledby="review-heading" @cancel.prevent="close">
    <header><h2 id="review-heading">发送前核对</h2>
      <span v-if="preview">草稿 v{{ preview.review.version }}</span></header>
    <main>
      <template v-if="preview">
        <dl>
          <dt>发件人</dt><dd>{{ preview.review.sender }}</dd>
          <dt>收件人</dt><dd>{{ preview.review.content.to_addresses.join('，') }}</dd>
          <dt>抄送</dt><dd>{{ preview.review.content.cc.join('，') || '无' }}</dd>
          <dt>主题</dt><dd>{{ preview.review.content.subject || '（无主题）' }}</dd>
        </dl>
        <p v-if="preview.review.original_id && !preview.review.in_reply_to">原信缺少有效邮件标识，可能无法归入原会话。</p>
        <div class="body">{{ preview.review.content.body }}</div>
      </template>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-else-if="sending" role="status">正在发送，请勿重复提交。</p>
      <p v-else-if="accepted" role="status">SMTP 服务已接受，草稿已移出草稿箱。最终送达以收件服务器为准。</p>
      <label v-else-if="preview?.previous?.status === 'unknown'">
        <p>{{ unknown }}</p>
        <input type="checkbox" v-model="checkedUnknown"/> 我已核对上次发信记录，仍要再次发送
      </label>
      <p v-else-if="preview">请核对所有地址和正文。点击确认后会立即发信，无法在此撤回。</p>
      <p v-else>正在核对已保存的版本…</p>
    </main>
    <footer>
      <button :disabled="sending" @click="close">{{ accepted ? '完成' : '返回修改' }}</button>
      <button v-if="canQuery" @click="query">查询发送结果</button>
      <button v-if="preview && !error && !accepted" class="primary"
        :disabled="sending || (preview.previous?.status === 'unknown' && !checkedUnknown)" @click="send">{{ sending ? '发送中…' : '确认发送' }}</button>
    </footer>
  </dialog>
</template>

<style scoped>
dialog { margin:auto; width:min(600px,94vw); border-radius:16px; color:inherit; }
dialog[open] { display:flex; flex-direction:column; max-height:90dvh; }
dialog::backdrop { background:#142e2966 }
header, footer { display:flex; align-items:center; gap:20px; padding:16px 22px; }
header { justify-content:space-between; border-bottom:1px solid var(--line); }
h2 { font-weight:650; font-size:18px; }
main { overflow:auto; padding:18px 22px; overflow-wrap:anywhere; }
dl { display:grid; grid-template-columns:58px 1fr; gap:8px; }
dt, span { color:var(--muted); }
dd,.body { white-space:pre-wrap; unicode-bidi:plaintext; }
.body { border-top:1px solid var(--line); padding:16px 0; margin-top:16px; }
p { color:#95502b; font-size:14px; }
[role=status] { color:var(--accent); }
footer { justify-content:flex-end; border-top:1px solid var(--line); }
</style>
