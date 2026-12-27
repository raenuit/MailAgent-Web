<script setup lang="ts">
import SendConfirmDialog from './SendConfirmDialog.vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Check, Copy, PenLine, Reply, Sparkles, X, LoaderCircle, Square, ChevronDown } from '@lucide/vue'
import { getEmail, type Account, type Message } from '../api/emails'
import { ask, cancelChat, ChatServiceError, type Writing } from '../api/chat'
import { DraftAutosave, DraftCollision, undoDraft, loadDraft, replyContext, type SavedDraft, type DraftState } from '../api/drafts'

const props = defineProps<{ boxes: Account[], original?: Message, draftId?: string, account: number | null,
  ai: boolean, practice: boolean, cloudDemo: boolean, local: boolean }>()
const emit = defineEmits<{ close: [sent?: boolean] }>()
const dialog = ref<HTMLDialogElement>()
const instruction = ref<HTMLTextAreaElement>()
const bodyInput = ref<HTMLTextAreaElement>()
const account = ref(props.original?.email_account_id ?? props.account ?? (props.boxes.length === 1 ? props.boxes[0].id : null))
const to = ref(''), cc = ref(''), subject = ref(''), body = ref('')
const prompt = ref(''), aiOpen = ref(props.ai)
const showCc = ref(false), loading = ref(true), busy = ref(false), copied = ref(false)
const generating = ref(false)
const source = ref('正在读取原文…'), warning = ref(''), error = ref(''), fatal = ref(''), note = ref('')
const state = ref<DraftState>('idle')
const grants = ref<number[]>([])
const recent = ref<string | null>()
const conflict = ref<SavedDraft>()
const status = { idle: '仅存本机', pending: '待保存', saving: '保存中…', saved: '已保存到本机', failed: '未保存', conflict: '版本冲突' }
const dirty = computed(() => !['idle', 'saved'].includes(state.value))
const allowed = computed(() => !!account.value && grants.value.includes(account.value))
const canAI = computed(() => props.practice || props.cloudDemo || props.local)
let editor: DraftAutosave
let run: AbortController | undefined
let runId = ''
const controller = new AbortController()

const undoable = ref<SavedDraft>()
async function undo() {
  if (!undoable.value || busy.value || dirty.value) return
  busy.value = true
  try {
    setEditor(await undoDraft(undoable.value))
    prior.value = []
    note.value = '已撤销上次 AI 修改。'
  } catch (e) {
    error.value = e instanceof Error ? e.message : '撤销失败'
  } finally {
    busy.value = false
  }
}

function setEditor(draft?: SavedDraft) {
  undoable.value = draft?.can_undo ? draft : undefined
  if (draft) {
    if (account.value !== draft.email_account_id) prior.value = []
    account.value = draft.email_account_id
    to.value = draft.content.to_addresses.join(', ')
    cc.value = draft.content.cc.join(', ')
    showCc.value = !!cc.value
    subject.value = draft.content.subject
    body.value = draft.content.body
  }
  conflict.value = undefined
  error.value = ''
  state.value = draft ? 'saved' : 'idle'
  editor = new DraftAutosave(props.original?.id ?? null, draft, s => {
    state.value = s
    if (s === 'pending') undoable.value = undefined
    if (s === 'conflict' && editor.error instanceof DraftCollision) {
      conflict.value = editor.error.current
      error.value = editor.error.message + '。本地输入仍保留，请先复制需要的内容。'
    } else if (s === 'failed') error.value = '保存失败，输入已保留，请重试。'
    else if (s === 'saved') error.value = ''
  })
}

function addresses(text: string) {
  return text.split(/[,，;；、]/).map(v => v.trim()).filter(Boolean)
}

function changed() {
  note.value = ''
  copied.value = false
  recent.value = null
  editor.edit({ account_id: account.value, content: { subject: subject.value, body: body.value,
    to_addresses: addresses(to.value), cc: addresses(cc.value) } })
}

async function openEditor() {
  loading.value = true
  fatal.value = ''
  try {
    const original = props.original
    if (props.draftId) {
      const saved = await loadDraft(props.draftId)
      if (saved.is_reply && (!original || saved.original_email_id !== original.id)) {
        throw new Error('关联原信已变化，请返回草稿箱核对。')
      }
      if (saved.is_reply) warning.value = '请核对草稿中的回复地址。'
      setEditor(saved)
    } else if (original) {
      const context = await replyContext(original.id, original.email_account_id)
      if (context.needs_review) warning.value = context.draft ? '请核对草稿中的回复地址。'
        : context.recipient ? '回复地址与发件人不同，请核对。'
        : '无法确定唯一回复地址，请手动填写。' + (context.candidates?.join('、') || '')
      to.value = context.recipient ?? ''
      const title = original.subject?.trim() || ''
      subject.value = /^re\s*[:：]/i.test(title) ? title : 'Re: ' + title
      setEditor(context.draft)
    } else {
      setEditor()
      const filter = props.account ? '?account_id=' + props.account : ''
      void fetch('/api/drafts/latest-new' + filter, { signal: controller.signal })
        .then(r => r.ok ? r.json() : null).then(id => { if (!editor.revision && state.value === 'idle') recent.value = id })
        .catch(() => {})
    }
  } catch (e) {
    fatal.value = e instanceof Error ? e.message : '无法打开草稿。'
  } finally {
    loading.value = false
    await nextTick()
    if (aiOpen.value) instruction.value?.focus()
    else if (props.original) bodyInput.value?.focus()
    else dialog.value?.querySelector('input')?.focus()
  }
}

async function reopen(id: string, discard = false) {
  if (discard && !confirm('放弃编辑区未保存的内容，读取本机最新版？')) return
  busy.value = true
  try {
    setEditor(await loadDraft(id))
    recent.value = null
  } catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}

const checking = ref<SavedDraft>()
async function reviewSend() {
  if (busy.value || proposal.value || checking.value) return
  busy.value = true
  try {
    checking.value = await editor.flush()
    if (!checking.value) error.value = '请先填写草稿。'
  } catch { /* 保存错误由编辑器显示 */ }
  finally { busy.value = false }
}

async function save(close = false) {
  if (busy.value) return
  if (close && proposal.value && !confirm('关闭将放弃这份未采用的 AI 建议，继续吗？')) return
  if (loading.value || fatal.value) { if (close) emit('close'); return }
  if (close && dirty.value && ['conflict', 'failed'].includes(state.value)) {
    if (confirm('有未保存的内容。确定放弃本次修改并关闭？')) emit('close')
    return
  }
  busy.value = true
  try {
    await editor.flush()
    if (close) emit('close')
  } catch { /* 状态回调提示冲突或保留重试入口 */ }
  finally { busy.value = false }
}

type Proposal = { subject: string, body: string, version: number }
const proposal = ref<Proposal>()
const decision = ref<HTMLElement>()
watch(proposal, value => {
  if (value) decision.value?.scrollIntoView({ block: 'nearest' })
}, { flush: 'post' })
const prior = ref<string[]>([])

async function applySuggestion(value: Proposal, revision: number) {
  if (revision !== editor.revision || dirty.value) {
    proposal.value = value
    note.value = ''
    return
  }
  const original = { subject: subject.value, body: body.value }
  subject.value = value.subject
  body.value = value.body
  copied.value = false
  try {
    const saved = await editor.applyGenerated({
      account_id: account.value, content: { subject: value.subject, body: value.body,
        to_addresses: addresses(to.value), cc: addresses(cc.value) },
    }, revision)
    if (!saved) return
    undoable.value = saved.can_undo ? saved : undefined
    prior.value = [...prior.value, prompt.value.trim()].slice(-4)
    prompt.value = ''
    proposal.value = undefined
    note.value = '已保存，请核对内容和收件人。'
  } catch (e) {
    note.value = ''
    if (e instanceof DraftCollision) {
      subject.value = original.subject
      body.value = original.body
      proposal.value = value
      if (e.current) {
        setEditor(e.current)
        note.value = '另一窗口已修改，编辑区已载入最新版。'
      }
    } else {
      // 保存失败时保留当前编辑区与待重试快照一致。
      proposal.value = undefined
    }
  }
}

async function acceptProposal() {
  if (!proposal.value || busy.value || !confirm('用 AI 建议替换当前主题和正文？收件人和抄送保持不变。')) return
  busy.value = true
  try {
    await editor.flush()
    await applySuggestion(proposal.value, editor.revision)
  } catch { /* 未能保存当前手改时仍保留建议。 */ }
  finally { busy.value = false }
}

async function generate() {
  if (!account.value || !allowed.value || !prompt.value.trim() || busy.value || proposal.value) return
  busy.value = true
  error.value = note.value = ''
  recent.value = null
  try {
    const current = await editor.flush()
    const revision = editor.revision
    const writing: Writing = {
      account_id: account.value, request_id: crypto.randomUUID(), editor_preview: true,
      prior_requests: prior.value,
      ...(current ? { mode: 'edit', draft_id: current.id, expected_version: current.version }
        : props.original ? { mode: 'reply', original_email_id: props.original.id } : { mode: 'new' }),
    }
    run = new AbortController()
    generating.value = true
    note.value = '正在起草，可以继续编辑…'
    const result: { suggestion?: Proposal } = {}
    await ask(prompt.value.trim(), [account.value], run.signal, frame => {
      if (frame.event === 'start') runId = frame.run_id
      if (frame.event === 'error') { error.value = frame.message; note.value = '' }
      if (frame.event === 'done') {
        result.suggestion = frame.draft_proposal
        if (!result.suggestion) note.value = frame.text
      }
    }, undefined, { writing })
    generating.value = false
    if (result.suggestion && !run.signal.aborted) {
      if (result.suggestion.version !== (current?.version ?? 0)) throw new Error()
      await applySuggestion(result.suggestion, revision)
    }
  } catch (e) {
    note.value = ''
    if (!error.value) error.value = run?.signal.aborted ? '已停止生成，编辑内容已保留。'
      : e instanceof ChatServiceError ? e.message : '生成中断，编辑区已保留。请核对保存状态。'
  } finally {
    generating.value = false
    run = undefined
    runId = ''
    busy.value = false
  }
}

function stop() {
  if (runId) cancelChat(runId)
  run?.abort()
}

async function copy() {
  try { await navigator.clipboard.writeText(body.value); copied.value = true }
  catch { error.value = '无法访问剪贴板，请手动复制正文。' }
}

function beforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value || busy.value || proposal.value) { event.preventDefault(); event.returnValue = true }
}

onMounted(() => {
  dialog.value?.showModal()
  window.addEventListener('beforeunload', beforeUnload)
  if (props.practice || props.cloudDemo) grants.value = props.boxes.map(b => b.id)
  else if (props.local) void fetch('/api/assistant/settings', { signal: controller.signal })
    .then(r => r.ok ? r.json() : null).then(data => { grants.value = data?.account_ids ?? [] }).catch(() => {})
  if (props.original) void getEmail(props.original.id, controller.signal)
    .then(m => { source.value = m.body_text || '本地暂无可读正文。' })
    .catch(() => { source.value = '原文读取失败。' })
  void openEditor()
})
onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', beforeUnload)
  controller.abort()
  stop()
})
</script>

<template>
  <dialog ref="dialog" :class="{ replying: original }" aria-labelledby="editor-title"
    @cancel.prevent="save(true)" @keydown.ctrl.s.prevent="save()">
    <header>
      <Reply v-if="original"/><PenLine v-else/>
      <h2 id="editor-title">{{ original ? '回复邮件' : '写邮件' }}</h2>
      <span class="ml-auto flex items-center gap-1 text-xs" :class="{ warn: ['failed','conflict'].includes(state) }" role="status">
        <Check v-if="state === 'saved'"/>{{ status[state] }}
      </span>
      <button class="icon" aria-label="关闭编辑器" :disabled="busy" @click="save(true)"><X/></button>
    </header>
    <div v-if="loading || fatal" class="p-10 text-center" role="status">
      {{ fatal || '正在准备草稿…' }} <button v-if="fatal" class="retry" @click="openEditor">重试</button>
    </div>
    <div v-else class="workspace">
      <details v-if="original" open class="source">
        <summary><ChevronDown/>原邮件</summary>
        <h3>{{ original.subject || '（无主题）' }}</h3>
        <div class="muted text-xs">{{ original.sender }}</div>
        <p dir="auto">{{ source }}</p>
      </details>
      <div class="editor">
        <div class="content">
          <button v-if="recent" class="resume" :disabled="busy" @click="reopen(recent)">继续编辑最近一封新信草稿</button>
          <fieldset :disabled="busy && !generating" @input="changed">
            <label>发件人
              <select v-model="account" :disabled="!!original || busy || !!proposal" @input.stop @change="prior = []; changed()">
                <option :value="null" disabled>选择发件邮箱</option>
                <option v-for="box in boxes" :key="box.id" :value="box.id">{{ box.email }}</option>
              </select>
            </label>
            <div class="line">
              <label>收件人<input v-model="to" type="text" placeholder="多个地址用逗号分隔" autocomplete="off"/></label>
              <button v-if="!showCc" @click="showCc = true">抄送</button>
            </div>
            <p v-if="warning" class="warn text-xs pt-2">{{ warning }}</p>
            <label v-if="showCc">抄送<input v-model="cc" placeholder="抄送地址" autocomplete="off"/></label>
            <label>主题<input v-model="subject" placeholder="填写邮件主题"/></label>
            <textarea ref="bodyInput" v-model="body" aria-label="邮件正文" dir="auto"
              :placeholder="original ? '在这里写下你的回复…' : '在这里撰写邮件正文…'"></textarea>
          </fieldset>
          <div v-if="aiOpen && canAI" class="assist">
            <div class="flex items-center gap-2">
              <Sparkles/><strong>{{ practice ? '离线起草练习' : 'AI 写作' }}</strong>
              <button class="icon ml-auto" aria-label="收起 AI 写作" :disabled="busy || !!proposal" @click="aiOpen = false"><X/></button>
            </div>
            <details v-if="prior.length" class="history">
              <summary>已采用的写作要求（最近 {{ prior.length }} 次）</summary>
              <ol><li v-for="(item, index) in prior" :key="index">{{ item }}</li></ol>
            </details>
            <div v-if="proposal" class="proposal" role="status">
              <div ref="decision">
                <strong>草稿有修改，AI 建议尚未采用</strong>
                <div class="flex items-center gap-3 flex-wrap mt-2">
                  <button class="action" :disabled="busy" @click="proposal = undefined; note = ''">保留当前稿</button>
                  <button class="underline" :disabled="busy || state === 'conflict'" @click="acceptProposal">采用 AI 建议</button>
                </div>
              </div>
              <div class="alternative"><b>{{ proposal.subject }}</b><p>{{ proposal.body }}</p></div>
            </div>
            <template v-else>
            <textarea ref="instruction" v-model="prompt" :disabled="busy" rows="2" maxlength="4000"
              aria-label="写作要求" :placeholder="original ? '例如，确认参加，并询问需要准备哪些材料' : '例如，给导师写信，询问明天下午能否讨论论文'"
              @keydown.ctrl.enter.prevent="generate"></textarea>
            <div class="flex gap-3 items-center">
              <p class="text-xs flex-1">{{ !account ? '请先选择发件邮箱。' : !allowed ? '请先在 AI 模型设置中授权此邮箱。仍可手动写信。'
                : practice ? '使用离线模板，不会请求云端。' : '起草时将写作要求、相关原文和草稿提供给已配置的模型。' }}</p>
              <button v-if="generating" class="action" @click="stop"><Square/>停止</button>
              <button v-else class="action" :disabled="busy || !allowed || !prompt.trim() || state === 'conflict'" @click="generate">
                <Sparkles/>{{ body ? 'AI 改写' : '生成草稿' }}
              </button>
            </div>
            </template>
          </div>
          <p v-if="note" role="status" class="info"><LoaderCircle v-if="busy" class="animate-spin"/>{{ note }}</p>
          <p v-if="error" role="alert" class="warn text-sm mt-3">{{ error }}
            <button v-if="conflict" class="underline" @click="reopen(conflict.id, true)">载入最新版</button>
          </p>
        </div>
        <div class="actions">
          <button v-if="undoable && !proposal" class="action" :disabled="busy || dirty" @click="undo">撤销上次 AI 修改</button>
          <button v-if="!aiOpen && canAI" class="action" @click="aiOpen = true; nextTick(() => instruction?.focus())"><Sparkles/>AI 写作</button>
          <button :disabled="!body" class="plain" @click="copy"><Copy/>{{ copied ? '已复制' : '复制正文' }}</button>
          <button class="primary ml-auto" :disabled="busy || !!proposal || state === 'conflict'" @click="reviewSend">核对发送</button>
          <button class="action" :disabled="busy || state === 'conflict'" @click="state === 'failed' ? save() : save(true)">
            {{ state === 'failed' ? '重试保存' : state === 'saved' || state === 'idle' ? '完成' : '保存并关闭' }}
          </button>
        </div>
      </div>
    </div>
    <SendConfirmDialog v-if="checking" :draft="checking" @close="checking = undefined" @sent="emit('close', true)"/>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(720px, 95vw); max-width: 100%; max-height: 94dvh; color: inherit; border-radius: 18px; box-shadow: 0 22px 90px #09292335; }
dialog.replying { width: min(1120px, 95vw); }
dialog::backdrop { background: #13373055; }
header { height: 60px; color: var(--accent); }
h2 { font-size: 17px; font-weight: 650; }
.workspace { display: flex; max-height: calc(94dvh - 60px); }
.source { width: 40%; overflow: auto; background: #f5f9f7; border-right: 1px solid var(--line); padding: 24px; overflow-wrap: anywhere; }
summary { display: flex; align-items: center; gap: 6px; cursor: pointer; color: var(--accent); }
.source:not([open]) svg { transform: rotate(-90deg); }
h3 { font-weight: 600; font-size: 17px; margin: 20px 0 6px; }
.source p { white-space: pre-wrap; margin-top: 20px; line-height: 1.8; }
.editor { min-width: 0; display: flex; flex-direction: column; flex: 1; }
.content { padding: 10px 26px 18px; overflow: auto; }
fieldset { min-width: 0; }
label, .line { display: flex; align-items: center; gap: 14px; min-height: 46px; color: var(--muted); border-bottom: 1px solid var(--line); }
label:focus-within, .line:focus-within { border-color: var(--accent); }
.line label { flex: 1; min-width: 0; border: 0; }
.line button, .resume { color: var(--accent); font-size: 13px; }
.resume { padding: 6px 0; text-decoration: underline; }
input, select { flex: 1; min-width: 0; outline: none; color: #203833; padding: 8px 0; }
textarea { display: block; width: 100%; resize: vertical; outline-color: var(--accent); }
fieldset textarea { padding: 16px 0; height: clamp(165px, 30dvh, 330px); font-size: 16px; line-height: 1.75; }
.assist { background: #f0f7f4; color: var(--accent); border-radius: 13px; padding: 8px 14px 14px; }
.history { font-size: 13px; margin: 4px 0 10px; }
.history ol { list-style: decimal; margin: 6px 0 0 24px; max-height: 110px; overflow: auto; overflow-wrap: anywhere; }
.proposal { margin-top: 8px; }
.alternative { color: #203833; padding: 12px; margin: 10px 0; background: white; border-radius: 8px; max-height: 220px; overflow: auto; overflow-wrap: anywhere; white-space: pre-wrap; }
.assist textarea { background: white; margin: 6px 0 12px; border: 1px solid #cde1d8; border-radius: 8px; padding: 9px 11px; color: #203833; }
.assist p { color: var(--muted); }
.actions { flex-wrap: wrap; flex-shrink: 0; display: flex; gap: 14px; align-items: center; padding: 14px 24px; border-top: 1px solid var(--line); }
.plain, .action, .info { display: flex; align-items: center; gap: 6px; color: var(--accent); }
.action { border-radius: 8px; padding: 8px 12px; background: #e0f1e9; font-weight: 600; }
.action:hover:enabled { background: #cfebdf; }
.info { font-size: 13px; margin-top: 10px; }
.warn { color: #ab431e; overflow-wrap: anywhere; }
@media (max-width: 800px) {
  .workspace { flex-direction: column; }
  .source { width: 100%; max-height: 20dvh; padding: 12px 18px; flex-shrink: 0; }
  .editor { flex: 1 1 auto; min-height: 0; }
  .content { padding: 6px 16px 14px; }
  .actions { padding: 12px; gap: 10px; font-size: 13px; }
  .actions button { padding: 8px; }
}
</style>
