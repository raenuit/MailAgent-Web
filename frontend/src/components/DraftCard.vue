<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Check, LoaderCircle, Paperclip, Send, Upload, X } from '@lucide/vue'
import {
  previewDraft,
  removeDraftAttachment,
  sendDraft,
  uploadDraftAttachment,
  type DraftDetail,
  type DraftRef,
} from '../api/chat'

const props = defineProps<{ draft: DraftRef }>()

const dialog = ref<HTMLDialogElement>()
const fileInput = ref<HTMLInputElement>()
const open = ref(false)
const loading = ref(false)
const sending = ref(false)
const attBusy = ref<'upload' | 'remove' | null>(null)
const sent = ref(false)
const error = ref('')
const currentRef = ref<DraftRef>({ ...props.draft })
const detail = ref<DraftDetail | null>(null)
let controller: AbortController | undefined

const busy = computed(() => loading.value || sending.value || attBusy.value !== null)

function syncRef(next: DraftDetail) {
  detail.value = next
  currentRef.value = {
    ...currentRef.value,
    account_name: next.account_name,
    mailbox: next.mailbox,
    email_id: next.email_id,
    revision: next.revision,
    subject: next.subject,
    to: next.to,
    cc: next.cc,
  }
}

function formatSize(size?: number | null): string {
  if (!size || size <= 0) return ''
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

async function loadLatest() {
  controller?.abort()
  controller = new AbortController()
  loading.value = true
  error.value = ''
  try {
    syncRef(await previewDraft(currentRef.value, controller.signal))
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
  if (sending.value || attBusy.value !== null) return
  controller?.abort()
  open.value = false
  dialog.value?.close()
}

function pickFiles() {
  if (busy.value || !detail.value) return
  fileInput.value?.click()
}

async function onFilesSelected(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (!files.length || !detail.value || busy.value) return
  attBusy.value = 'upload'
  error.value = ''
  try {
    for (const file of files) {
      if (file.size > 25 * 1024 * 1024) {
        throw new Error(`附件「${file.name}」超过 25 MB 上限。`)
      }
      const next = await uploadDraftAttachment(
        detail.value.account_name,
        detail.value.email_id,
        detail.value.revision,
        file,
      )
      syncRef(next)
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : '上传附件失败'
  } finally {
    attBusy.value = null
  }
}

async function onRemoveAttachment(attId: string) {
  if (!detail.value || busy.value) return
  attBusy.value = 'remove'
  error.value = ''
  try {
    const next = await removeDraftAttachment(
      detail.value.account_name,
      detail.value.email_id,
      detail.value.revision,
      attId,
    )
    syncRef(next)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '移除附件失败'
  } finally {
    attBusy.value = null
  }
}

async function confirmSend() {
  if (!detail.value || busy.value || sent.value || !detail.value.to.length) return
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
        <strong>{{ currentRef.subject }}</strong>
      </div>
      <p class="sub">
        账号：{{ currentRef.account_name }}
        <template v-if="currentRef.to.length"> · 收件人：{{ currentRef.to.join('，') }}</template>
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
        <button class="icon" type="button" aria-label="取消发送" :disabled="sending || attBusy !== null" @click="closeConfirm"><X/></button>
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
        <div class="atts">
          <div class="att-head">
            <p class="att-title flex items-center gap-1"><Paperclip :size="13"/> 附件（{{ detail.attachments.length }}）</p>
            <input ref="fileInput" type="file" multiple hidden @change="onFilesSelected"/>
            <button type="button" class="att-add" :disabled="busy" @click="pickFiles">
              <LoaderCircle v-if="attBusy === 'upload'" :size="12" class="animate-spin"/>
              <Upload v-else :size="12"/>
              {{ attBusy === 'upload' ? '上传中…' : '添加附件' }}
            </button>
          </div>
          <ul v-if="detail.attachments.length" class="att-list">
            <li v-for="(att, i) in detail.attachments" :key="att.id ?? `${att.name}-${i}`" class="att-item">
              <span class="att-name">{{ att.name }}<span v-if="formatSize(att.size)" class="att-size">（{{ formatSize(att.size) }}）</span></span>
              <button
                v-if="att.id"
                type="button"
                class="att-rm"
                :disabled="busy"
                :aria-label="`移除附件 ${att.name}`"
                @click="onRemoveAttachment(att.id)"
              >
                <X :size="12"/>
              </button>
            </li>
          </ul>
          <p v-else class="att-empty">暂无附件（单个 ≤ 25 MB，附加后立即清理本机临时文件）。</p>
        </div>
        <article class="body">{{ detail.body || '（正文为空）' }}</article>
      </template>

      <p v-if="error" role="alert" class="err">{{ error }}</p>

      <footer class="actions">
        <button type="button" class="ghost" :disabled="busy" @click="loadLatest">刷新草稿</button>
        <button type="button" class="ghost ml-auto" :disabled="sending || attBusy !== null" @click="closeConfirm">取消</button>
        <button
          type="button"
          class="primary"
          :disabled="busy || !detail || !detail.to.length"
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
  border: 1px solid var(--line); border-radius: 8px; background: #fbfdfc; }
.att-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.att-title { font-weight: 600; color: var(--accent); }
.att-add { display: inline-flex; align-items: center; gap: 4px; padding: 4px 9px; border-radius: 7px;
  border: 1px solid #b9ddd0; background: #eaf6f1; color: var(--accent); font-size: 12px; cursor: pointer; }
.att-add:disabled { opacity: 0.6; cursor: not-allowed; }
.att-list { display: flex; flex-direction: column; gap: 5px; margin-top: 7px; }
.att-item { display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 4px 8px; border-radius: 6px; background: #f2f7f5; color: inherit; }
.att-name { min-width: 0; overflow-wrap: anywhere; }
.att-size { color: var(--muted); }
.att-rm { display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px;
  border-radius: 5px; color: var(--muted); flex: none; cursor: pointer; }
.att-rm:hover { background: #fbeae7; color: #a23b2b; }
.att-rm:disabled { opacity: 0.5; cursor: not-allowed; }
.att-empty { margin-top: 5px; font-size: 11px; color: var(--muted); }
.body { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; font-size: 14px;
  padding: 10px 12px; border: 1px solid var(--line); border-radius: 10px; max-height: 42dvh; overflow: auto; background: #fbfdfc; }
.err { color: #a23b2b; font-size: 13px; margin-top: 10px; }
.actions { display: flex; align-items: center; gap: 8px; margin-top: 16px; flex-wrap: wrap; }
.ghost { padding: 7px 12px; border: 1px solid var(--line); border-radius: 9px; font-size: 13px; background: white; }
.primary { padding: 7px 14px; border-radius: 9px; font-size: 13px; }
code { font-size: 11px; background: #e6efea; padding: 1px 4px; border-radius: 4px; }
</style>
