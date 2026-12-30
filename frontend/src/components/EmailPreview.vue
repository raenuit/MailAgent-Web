<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { LoaderCircle, Mail, Paperclip, Trash2, X } from '@lucide/vue'
import { deleteEmail, fetchEmailDetail, type EmailDetail, type EmailSource } from '../api/chat'

const props = defineProps<{ source: EmailSource }>()
const emit = defineEmits<{ close: [], deleted: [source: EmailSource] }>()

const dialog = ref<HTMLDialogElement>()
const loading = ref(true)
const error = ref('')
const detail = ref<EmailDetail | null>(null)
const confirmingDelete = ref(false)
const deleting = ref(false)
const deleted = ref(false)
let controller: AbortController | undefined

function formatSize(size?: number | null): string {
  if (!size || size <= 0) return ''
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

onMounted(async () => {
  dialog.value?.showModal()
  controller = new AbortController()
  try {
    detail.value = await fetchEmailDetail(props.source, controller.signal)
  } catch (e) {
    if (!controller.signal.aborted) {
      error.value = e instanceof Error ? e.message : '读取邮件正文失败'
    }
  } finally {
    loading.value = false
  }
})

async function confirmDelete() {
  if (!detail.value || deleting.value || deleted.value) return
  deleting.value = true
  error.value = ''
  try {
    await deleteEmail(detail.value.account_name, detail.value.email_id, detail.value.mailbox)
    deleted.value = true
    confirmingDelete.value = false
    emit('deleted', props.source)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '删除邮件失败'
  } finally {
    deleting.value = false
  }
}

onBeforeUnmount(() => {
  controller?.abort()
})
</script>

<template>
  <dialog ref="dialog" aria-labelledby="mail-preview-title" @cancel.prevent="emit('close')">
    <div class="sheet">
      <header class="head flex items-start gap-3">
        <Mail class="symbol"/>
        <div class="min-w-0 flex-1">
          <h2 id="mail-preview-title">{{ detail?.subject || props.source.subject || '（无主题）' }}</h2>
          <p class="sub">{{ props.source.account_name }} · {{ detail?.mailbox || props.source.mailbox || props.source.mailbox_role || 'INBOX' }}（只读 · 不改变未读状态）</p>
        </div>
        <button class="icon" type="button" aria-label="关闭原信" @click="emit('close')"><X/></button>
      </header>

      <div v-if="loading" class="state">
        <LoaderCircle class="animate-spin"/> 正在通过 MCP 实时读取原信正文…
      </div>
      <div v-else-if="error" class="state error" role="alert">{{ error }}</div>
      <template v-else-if="detail">
        <dl class="meta">
          <div><dt>发件人</dt><dd>{{ detail.sender || props.source.sender || '—' }}</dd></div>
          <div v-if="detail.to.length"><dt>收件人</dt><dd>{{ detail.to.join('，') }}</dd></div>
          <div v-if="detail.cc.length"><dt>抄送</dt><dd>{{ detail.cc.join('，') }}</dd></div>
          <div><dt>日期</dt><dd>{{ detail.date || props.source.date || '—' }}</dd></div>
        </dl>

        <div v-if="detail.attachments.length" class="atts">
          <p class="att-title flex items-center gap-1"><Paperclip :size="14"/> 附件（{{ detail.attachments.length }}，仅显示名称）</p>
          <ul>
            <li v-for="(att, i) in detail.attachments" :key="i">
              {{ att.name }}<span v-if="formatSize(att.size)" class="size">（{{ formatSize(att.size) }}）</span>
            </li>
          </ul>
        </div>

        <article class="body">{{ detail.body || '（此邮件正文为空）' }}</article>

        <footer class="del-bar">
          <span v-if="deleted" class="del-done">已从邮箱中永久删除。</span>
          <template v-else-if="!confirmingDelete">
            <span class="sub">仅在你确认后直调 <code>delete_emails</code>，AI 无删信权限。</span>
            <button type="button" class="del-btn" @click="confirmingDelete = true">
              <Trash2 :size="13"/> 永久删除此邮件
            </button>
          </template>
          <template v-else>
            <span class="del-warn">确认永久删除（不经过回收站，不可恢复）？</span>
            <div class="del-actions">
              <button type="button" class="ghost" :disabled="deleting" @click="confirmingDelete = false">取消</button>
              <button type="button" class="del-confirm" :disabled="deleting" @click="confirmDelete">
                {{ deleting ? '删除中…' : '确认永久删除' }}
              </button>
            </div>
          </template>
        </footer>
      </template>
    </div>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(680px, calc(100vw - 24px)); max-height: 90dvh; border-radius: 18px;
  color: inherit; box-shadow: 0 20px 80px #132e2933; overflow: auto; }
dialog::backdrop { background: #152f2b66; }
.sheet { padding: clamp(16px, 4vw, 24px); }
.head { padding-bottom: 12px; border-bottom: 1px solid var(--line); }
.symbol { color: var(--accent); margin-top: 3px; flex: none; }
h2 { font-size: 18px; font-weight: 650; line-height: 1.4; overflow-wrap: anywhere; }
.sub { font-size: 12px; color: var(--muted); margin-top: 3px; }
.state { padding: 28px 12px; display: flex; align-items: center; justify-content: center; gap: 8px;
  color: var(--muted); font-size: 14px; }
.state.error { color: #a23b2b; }
.meta { margin: 14px 0; padding: 10px 12px; background: #f4f8f6; border-radius: 10px; font-size: 13px;
  display: flex; flex-direction: column; gap: 5px; }
.meta > div { display: flex; gap: 8px; }
dt { color: var(--muted); flex: none; width: 48px; }
dd { min-width: 0; overflow-wrap: anywhere; }
.atts { margin-bottom: 12px; padding: 9px 12px; border: 1px solid var(--line); border-radius: 10px; font-size: 13px; }
.att-title { font-weight: 600; color: var(--accent); margin-bottom: 4px; }
.atts ul { list-style: disc; padding-left: 18px; color: var(--muted); }
.size { font-size: 12px; }
.body { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.75; font-size: 14px;
  padding-top: 6px; max-height: 50dvh; overflow: auto; }
.del-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--line); }
.del-btn { display: inline-flex; align-items: center; gap: 5px; padding: 6px 11px; border-radius: 8px;
  border: 1px solid #e6c6c1; color: #a23b2b; background: white; font-size: 12px; }
.del-btn:hover { background: #fdf3f1; }
.del-warn { font-size: 12px; color: #a23b2b; font-weight: 600; }
.del-actions { display: flex; gap: 6px; }
.ghost { padding: 5px 10px; border: 1px solid var(--line); border-radius: 8px; font-size: 12px; background: white; }
.del-confirm { padding: 5px 11px; border-radius: 8px; font-size: 12px; background: #a23b2b; color: white; }
.del-done { font-size: 13px; color: #a23b2b; font-weight: 600; }
code { font-size: 11px; background: #e6efea; padding: 1px 4px; border-radius: 4px; }
</style>
