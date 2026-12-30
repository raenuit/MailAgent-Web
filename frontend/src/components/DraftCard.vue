<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { Check, LoaderCircle, Paperclip, Send, X } from '@lucide/vue'
import { previewDraft, sendDraft, type DraftDetail, type DraftRef } from '../api/chat'

const props = defineProps<{ draft: DraftRef }>()

const dialog = ref<HTMLDialogElement>()
const open = ref(false)
const loading = ref(false)
const sending = ref(false)
const sent = ref(false)
const error = ref('')
const detail = ref<DraftDetail | null>(null)
let controller: AbortController | undefined

async function loadLatest() {
  controller?.abort()
  controller = new AbortController()
  loading.value = true
  error.value = ''
  try {
    detail.value = await previewDraft(props.draft, controller.signal)
  } catch (e) {
    if (!controller.signal.aborted) {
      error.value = e instanceof Error ? e.message : '读取草稿失败'
    }
  } finally {
    loading.value = false
  }
}

async function openConfirm() {
  if (sent.value) return
  open.value = true
  dialog.value?.showModal()
  await loadLatest()
}

function closeConfirm() {
  if (sending.value) return
  controller?.abort()
  open.value = false
  dialog.value?.close()
}

async function confirmSend() {
  if (!detail.value || sending.value || sent.value || !detail.value.to.length) return
  sending.value = true
  error.value = ''
  try {
    await sendDraft(detail.value.account_name, detail.value.email_id, detail.value.revision)
    sent.value = true
    open.value = false
    dialog.value?.close()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '发送失败，请重试'
  } finally {
    sending.value = false
  }
}

onBeforeUnmount(() => {
  controller?.abort()
})
</script>

<template>
  <div class="draft-card" :class="{ sent }">
    <div class="info">
      <div class="title-row">
        <span class="tag">{{ sent ? '已发送' : '待确认草稿' }}</span>
        <strong>{{ draft.subject }}</strong>
      </div>
      <p class="sub">
        账号：{{ draft.account_name }}
        <template v-if="draft.to.length"> · 收件人：{{ draft.to.join('，') }}</template>
        <template v-else> · （未填写收件人）</template>
      </p>
    </div>
    <span v-if="sent" class="done-badge"><Check :size="14"/> 已发出</span>
    <button v-else type="button" class="send-btn" @click="openConfirm">
      <Send :size="13"/> 核对并发送
    </button>
  </div>

  <dialog ref="dialog" aria-labelledby="draft-send-title" @cancel.prevent="closeConfirm">
    <div class="sheet">
      <header class="head flex items-start gap-3">
        <Send class="symbol"/>
        <div class="min-w-0 flex-1">
          <h2 id="draft-send-title">核对并发送草稿</h2>
          <p class="hint">仅在你亲手点击「确认发送」后通过乐观锁 <code>send_draft</code> 发出；AI 无发信权限。</p>
        </div>
        <button class="icon" type="button" aria-label="取消发送" :disabled="sending" @click="closeConfirm"><X/></button>
      </header>

      <div v-if="loading" class="state">
        <LoaderCircle class="animate-spin"/> 正在读取邮箱里的最新草稿…
      </div>
      <template v-else-if="detail">
        <dl class="meta">
          <div><dt>发件账号</dt><dd>{{ detail.account_name }}</dd></div>
          <div><dt>收件人</dt><dd :class="{ warn: !detail.to.length }">{{ detail.to.length ? detail.to.join('，') : '未填写收件人，无法发送' }}</dd></div>
          <div v-if="detail.cc.length"><dt>抄送</dt><dd>{{ detail.cc.join('，') }}</dd></div>
          <div v-if="detail.bcc.length"><dt>密送</dt><dd>{{ detail.bcc.join('，') }}</dd></div>
          <div><dt>主题</dt><dd>{{ detail.subject }}</dd></div>
        </dl>
        <div v-if="detail.attachments.length" class="atts">
          <p class="att-title flex items-center gap-1"><Paperclip :size="13"/> 附件（{{ detail.attachments.length }}）</p>
          <span>{{ detail.attachments.map(a => a.name).join('、') }}</span>
        </div>
        <article class="body">{{ detail.body || '（正文为空）' }}</article>
      </template>

      <p v-if="error" role="alert" class="err">{{ error }}</p>

      <footer class="actions">
        <button type="button" class="ghost" :disabled="loading || sending" @click="loadLatest">刷新草稿</button>
        <button type="button" class="ghost ml-auto" :disabled="sending" @click="closeConfirm">取消</button>
        <button
          type="button"
          class="primary"
          :disabled="loading || sending || !detail || !detail.to.length"
          @click="confirmSend"
        >
          {{ sending ? '发送中…' : '确认发送' }}
        </button>
      </footer>
    </div>
  </dialog>
</template>

<style scoped>
.draft-card { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 11px 14px; border: 1px solid #b9ddd0; border-radius: 12px; background: #f2faf6; margin: 10px 0; }
.draft-card.sent { background: #f4f7f5; border-color: var(--line); }
.info { min-width: 0; flex: 1; }
.title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 14px; }
.tag { font-size: 11px; padding: 2px 7px; border-radius: 99px; background: #d8f1e6; color: #126450; font-weight: 600; }
.draft-card.sent .tag { background: #e6ece9; color: var(--muted); }
.sub { font-size: 12px; color: var(--muted); margin-top: 3px; overflow-wrap: anywhere; }
.send-btn { display: inline-flex; align-items: center; gap: 6px; padding: 7px 12px; border-radius: 9px;
  background: var(--accent); color: white; font-size: 13px; flex: none; }
.send-btn:hover { opacity: 0.92; }
.done-badge { display: inline-flex; align-items: center; gap: 4px; font-size: 13px; color: var(--accent); font-weight: 600; }
dialog { margin: auto; width: min(620px, calc(100vw - 24px)); max-height: 90dvh; border-radius: 18px;
  color: inherit; box-shadow: 0 20px 80px #132e2933; overflow: auto; }
dialog::backdrop { background: #152f2b66; }
.sheet { padding: clamp(16px, 4vw, 24px); }
.head { padding-bottom: 12px; border-bottom: 1px solid var(--line); }
.symbol { color: var(--accent); margin-top: 3px; flex: none; }
h2 { font-size: 18px; font-weight: 650; }
.hint { font-size: 12px; color: var(--muted); margin-top: 3px; }
.state { padding: 24px 12px; display: flex; align-items: center; justify-content: center; gap: 8px;
  color: var(--muted); font-size: 14px; }
.meta { margin: 12px 0; padding: 10px 12px; background: #f4f8f6; border-radius: 10px; font-size: 13px;
  display: flex; flex-direction: column; gap: 5px; }
.meta > div { display: flex; gap: 8px; }
dt { color: var(--muted); flex: none; width: 60px; }
dd { min-width: 0; overflow-wrap: anywhere; }
.warn { color: #a23b2b; font-weight: 600; }
.atts { font-size: 12px; color: var(--muted); margin-bottom: 10px; padding: 8px 10px;
  border: 1px solid var(--line); border-radius: 8px; }
.att-title { font-weight: 600; color: var(--accent); margin-bottom: 2px; }
.body { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; font-size: 14px;
  padding: 10px 12px; border: 1px solid var(--line); border-radius: 10px; max-height: 42dvh; overflow: auto; background: #fbfdfc; }
.err { color: #a23b2b; font-size: 13px; margin-top: 10px; }
.actions { display: flex; align-items: center; gap: 8px; margin-top: 16px; flex-wrap: wrap; }
.ghost { padding: 7px 12px; border: 1px solid var(--line); border-radius: 9px; font-size: 13px; background: white; }
.primary { padding: 7px 14px; border-radius: 9px; font-size: 13px; }
code { font-size: 11px; background: #e6efea; padding: 1px 4px; border-radius: 4px; }
</style>
