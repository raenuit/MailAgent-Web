<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { ArrowLeft, ArrowUp, ChevronRight, History, LoaderCircle, Mail, MailOpen, Search, Sparkles, Square, X } from '@lucide/vue'
import ConversationList from './ConversationList.vue'
import TokenUsage from './TokenUsage.vue'
import type { ModelRound, UsageReport } from '../api/chat'
import InlineAnswer from './InlineAnswer.vue'
import AnswerCards from './AnswerCards.vue'
import { clearSummary, createConversation, loadConversation, type Conversation, type ConversationPage, type Turn, type Follow } from '../api/chat'
import { ask, cancelChat, ChatServiceError, type Activity, type Coverage, type Source } from '../api/chat'
import { getEmail, type Account, type Message } from '../api/emails'
import EmailReader from './EmailReader.vue'
import ChatDraftCard from './ChatDraftCard.vue'
import DraftEditor from './DraftEditor.vue'
import { loadDraft } from '../api/drafts'
type Target = { turn_id: number, ordinal: number, source: Source }
import type { DraftLink } from '../api/chat'

const props = defineProps<{ boxes: Account[], account: number | null, practice: boolean, cloudDemo: boolean }>()
const emit = defineEmits<{ close: [], settings: [] }>()
const dialog = ref<HTMLDialogElement>()
const input = ref<HTMLTextAreaElement>()
const feed = ref<HTMLDivElement>()
const scope = ref(props.account)
const ids = computed(() => scope.value === null ? props.boxes.map(b => b.id) : [scope.value])
const question = ref('')
const asked = ref('')
const askedScope = ref('')
const text = ref('')
const parts = ref<(string | number)[]>([])
const inlineCards = ref<(Source | null)[]>([])
function clearParts() {
  parts.value = []
  inlineCards.value = []
}
const error = ref('')
const answerElement = ref<HTMLElement>()
const progress = ref('')
const activities = ref<Activity[]>([])
function describeRound(round: ModelRound) {
  if (round.answer) return '生成最终回答'
  const names = round.finished ? round.requested : round.executed
  if (!names.length) return round.finished ? '未返回工具或回答' : '正在处理'
  const counts = new Map<string, number>()
  for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1)
  const parts = Array.from(counts, ([name, n]) => n > 1 ? name + ' × ' + n : name)
  if (round.finished && names.length !== round.executed.length)
    parts.push('提出 ' + names.length + ' 次，实际执行 ' + round.executed.length + ' 次')
  if (round.batches.length) {
    parts.push('内部正文核实 ' + round.batches.length + ' 次')
  }
  return parts.join(' · ')
}
function describe(item: Activity) {
  if (item.kind === 'direct') return '主模型直接阅读 · 已提供 ' + item.count + '/' + item.planned + ' 封正文'
  if (item.kind === 'skill') return '已加载技能 · ' + item.name
  if (item.kind === 'batch') return '正文核实'
    + ' · 第 ' + item.batch + ' 批 · ' + item.count + ' 封' + (item.error ? '（本批失败）' : '')
    + ' · 本阶段成功 ' + item.success + '/' + item.planned + ' 封'
  if (item.kind === 'read')
    return (item.has_text ? '已读取正文' : '本地无可读正文') + '《' + item.subject + '》'
  const { q, sender, days, start, end } = item.filters
  const filters = [
    q && '「' + q + '」', sender && '发件人含「' + sender + '」', days && '最近 ' + days + ' 天',
    start && '从 ' + start, end && '截至 ' + end,
  ].filter(Boolean).join(' · ')
  const label = '搜索' + (filters || '所选范围内的邮件')
  if (!item.total) return label + ' · 未命中'
  if (item.returned === 0) return label + ' · 命中 ' + item.total + ' 封，未请求预览'
  const page = item.page > 1 ? '第 ' + item.page + ' 页' : ''
  return label + ' · 命中 ' + item.total + ' 封，' + page + '返回 ' + item.returned + ' 封预览'
    + (page ? '（累计 ' + item.shown + ' 封）' : '')
}
const browsing = ref(false)
const more = ref(false)
const paging = ref(false)
let pageRequest: AbortController | undefined
function toggleList() {
  reading?.abort()
  reading = undefined
  browsing.value = !browsing.value
}
function newConversation() {
  scope.value = props.account
  reset()
}
function removed(id: string) {
  if (conversation.value?.conversation_id !== id) return
  stop()
  reset()
  browsing.value = true
}
async function restore(page: ConversationPage) {
  if (busy.value) return
  reset()
  conversation.value = { conversation_id: page.conversation_id, account_ids: page.account_ids }
  scope.value = page.account_ids.length === 1 ? page.account_ids[0]! : null
  more.value = page.has_more
  hasSummary.value = page.has_summary
  history.value = page.turns.slice(0, -1)
  current.value = page.turns.at(-1)
  parts.value = current.value?.parts ?? []
  inlineCards.value = current.value?.cards ?? []
  asked.value = current.value?.question ?? ''
  draftLinks.value = current.value?.drafts ?? []
  text.value = current.value?.answer ?? ''
  askedScope.value = '已从本机恢复'
  await nextTick()
  latestQuestion.value?.scrollIntoView({ block: 'start' })
  input.value?.focus({ preventScroll: true })
}
async function earlier() {
  const before = history.value[0]?.id
  if (!before || !conversation.value || paging.value || busy.value) return
  const request = pageRequest = new AbortController()
  paging.value = true
  sourceError.value = ''
  try {
    const page = await loadConversation(conversation.value.conversation_id, request.signal, before)
    if (request !== pageRequest) return
    const previous = feed.value?.scrollHeight ?? 0
    history.value = [...page.turns, ...history.value]
    more.value = page.has_more
    await nextTick()
    if (feed.value && request === pageRequest) feed.value.scrollTop += feed.value.scrollHeight - previous
  } catch (cause) {
    if (request === pageRequest)
      sourceError.value = cause instanceof ChatServiceError ? cause.message : '未能读取更早的记录。'
  } finally {
    if (request === pageRequest) paging.value = false
  }
}
const conversation = ref<Conversation>()
const history = ref<Turn[]>([])
const current = ref<Turn>()
const compact = ref(true)
const ignoreMemory = ref(false)
const longMemoryNote = ref('')
const hasSummary = ref(false)
async function removeSummary() {
  if (busy.value || paging.value || !conversation.value ||
      !window.confirm('清除本地摘要并关闭自动摘要？完整问答和原信都会保留。')) return
  const request = pageRequest = new AbortController()
  paging.value = true
  try {
    await clearSummary(conversation.value.conversation_id, request.signal)
    if (request !== pageRequest) return
    hasSummary.value = compact.value = false
    memoryNote.value = '已清除摘要，完整问答仍保留。'
  } catch {
    if (request === pageRequest) memoryNote.value = '未能清除摘要，请稍后重试。'
  } finally {
    if (request === pageRequest) paging.value = false
  }
}
const memoryNote = ref('')
const pinned = ref<Target>()
const draftLinks = ref<DraftLink[]>([])
const editing = ref<string>()
const editor = ref<{ draftId: string, original?: Message }>()
const draftRevision = ref<Record<string, number>>({})
function refreshDraft(id: string, deleted = false) {
  draftRevision.value[id] = (draftRevision.value[id] ?? 0) + 1
  if (!deleted) return
  if (editing.value === id) editing.value = undefined
  draftLinks.value = draftLinks.value.filter(d => d.draft_id !== id)
  for (const turn of [...history.value, current.value]) {
    if (turn?.drafts) turn.drafts = turn.drafts.filter(d => d.draft_id !== id)
  }
}
function closeEditor(sent = false) {
  if (editor.value) refreshDraft(editor.value.draftId, sent)
  editor.value = undefined
}
function modify(id: string) {
  sourceError.value = ''
  editing.value = id
  pinned.value = undefined
  input.value?.focus()
}
async function openDraft(id: string) {
  sourceError.value = ''
  reading?.abort()
  const request = reading = new AbortController()
  try {
    const draft = await loadDraft(id, request.signal)
    const original = draft.original_email_id ? await getEmail(draft.original_email_id, request.signal) : undefined
    if (request === reading) editor.value = { draftId: id, original }
  } catch {
    if (request === reading) sourceError.value = '草稿或关联原信不可用，请到草稿箱核对。'
  }
}
const latestQuestion = ref<HTMLElement>()
let retry: { key: string, id: string } | undefined
function pin(id: number, ordinal: number, source: Source) {
  sourceError.value = ''
  pinned.value = { turn_id: id, ordinal, source }
  editing.value = undefined
  input.value?.focus()
}
function reset() {
  clearParts()
  ignoreMemory.value = false
  longMemoryNote.value = ''
  hasSummary.value = false
  compact.value = true
  memoryNote.value = ''
  pageRequest?.abort()
  pageRequest = undefined
  paging.value = more.value = browsing.value = false
  activities.value = []
  sources.value = []
  coverage.value = undefined
  usage.value = undefined
  setup.value = false
  notes.value = askedScope.value = ''
  reading?.abort()
  reading = undefined
  conversation.value = current.value = pinned.value = retry = undefined
  draftLinks.value = []
  editing.value = undefined
  history.value = []
  asked.value = question.value = text.value = error.value = sourceError.value = ''
  input.value?.focus()
}
const busy = ref(false)
const sources = ref<Source[]>([])
const coverage = ref<Coverage>()
const usage = ref<UsageReport>()
const original = ref<Message>()
const sourceError = ref('')
const setup = ref(false)
const notes = ref('')
const examples = props.practice || props.cloudDemo ? ['查最近三封面试邮件，并分别起草回复。', '有哪些账单？', '查看快递'] : ['查最近三封面试邮件，并分别起草回复。', '帮我找最近一个月的账单和付款截止日期。']
let active: AbortController | undefined
let runId = ''
let reading: AbortController | undefined
onMounted(() => { dialog.value?.showModal(); input.value?.focus() })
onBeforeUnmount(() => { stop(); reading?.abort(); pageRequest?.abort() })

function stop() {
  if (!active) return
  if (runId) cancelChat(runId)
  active.abort()
  active = undefined
  busy.value = false
  clearParts()
  text.value = ''
  if (!question.value) question.value = asked.value
  error.value = '已停止生成。'
}
function back() {
  if (original.value) original.value = undefined
  else if (browsing.value) toggleList()
  else emit('close')
}
async function openMail(source: Source) {
  reading?.abort()
  const request = reading = new AbortController()
  sourceError.value = ''
  try {
    const message = await getEmail(source.id, request.signal)
    if (message.email_account_id !== source.email_account_id || message.id !== source.id) throw new Error()
    if (request === reading) original.value = message
  } catch {
    if (request === reading) sourceError.value = '原邮件已失效或暂时无法打开。'
  }
}
async function send() {
  if (busy.value || paging.value || browsing.value || !question.value.trim() || !ids.value.length) return
  reading?.abort()
  reading = undefined
  const card = pinned.value
  const request = active = new AbortController()
  draftLinks.value = []
  askedScope.value = props.boxes.find(b => b.id === scope.value)?.email ?? '全部邮箱'
  if (current.value) {
    history.value.push(current.value)
    current.value = undefined
  }
  longMemoryNote.value = ''
  clearParts()
  asked.value = question.value.trim()
  question.value = text.value = error.value = sourceError.value = notes.value = runId = ''
  memoryNote.value = ''
  progress.value = '正在检查授权…'
  sources.value = []
  coverage.value = undefined
  usage.value = undefined
  setup.value = false
  busy.value = true
  let pendingSources: Source[] = []
  let pendingCoverage: Coverage | undefined
  activities.value = []
  void nextTick(() => latestQuestion.value?.scrollIntoView({ block: 'start' }))
  try {
    if (!conversation.value) {
      const created = await createConversation(ids.value, request.signal)
      if (request !== active) return
      conversation.value = created
    }
    const key = JSON.stringify([asked.value, card, editing.value, history.value.at(-1)?.id])
    if (retry?.key !== key) retry = { key, id: crypto.randomUUID().replaceAll('-', '') }
    const follow: Follow = {
      conversation_id: conversation.value.conversation_id,
      expected_last_turn_id: history.value.at(-1)?.id ?? null,
      request_id: retry.id,
      compact: compact.value,
      ignore_memory: ignoreMemory.value,
      card: card && { turn_id: card.turn_id, ordinal: card.ordinal }
    }
    if (active !== request) return
    await ask(asked.value, conversation.value.account_ids, request.signal, frame => {
      if (request !== active) return
      switch (frame.event) {
        case 'start': runId = frame.run_id; break
        case 'draft_saved':
          refreshDraft(frame.draft_id)
          draftLinks.value = draftLinks.value.filter(link => link.draft_id !== frame.draft_id)
          draftLinks.value.push({ ordinal: frame.ordinal ?? 1, draft_id: frame.draft_id })
          draftLinks.value.sort((a,b) => a.ordinal - b.ordinal)
          if (frame.total) progress.value = '已保存 ' + draftLinks.value.length + '/' + frame.total + ' 份草稿'
          break
        case 'activity':
          activities.value.push(frame)
          if (feed.value && !text.value) {
            const el = feed.value
            if (el.scrollTop + el.clientHeight >= el.scrollHeight - 50)
              void nextTick(() => { el.scrollTop = el.scrollHeight })
          }
          break
        case 'long_memory': longMemoryNote.value = '本轮已加载 ' + frame.count + ' 条长期记忆'; break
        case 'memory': memoryNote.value = frame.message; hasSummary.value = frame.has_summary; break
        case 'progress':
          clearParts()
          text.value = ''
          progress.value = frame.step === 'compacting' ? '正在整理较早对话…'
            : frame.step === 'recall_history' ? '正在核对较早问答…'
            : frame.step === 'body'
              ? '正在核实正文' + ' · 第 ' + frame.batch + ' 批 · 已发送 ' + frame.sent + '/' + frame.planned + ' 封'
            : frame.step === 'load_skill' ? '正在加载技能说明…'
            : frame.step === 'analyze_emails' ? '正在分批筛选和核实邮件…'
            : frame.step === 'read_draft' ? '正在读取最新草稿…'
            : frame.step === 'save_draft' ? '正在保存本地草稿…'
            : frame.step === 'read_mail' ? '正在读取邮件正文…'
            : frame.step === 'search_mail' ? '正在搜索本地邮件…'
            : frame.step === 'revision' ? '正在修正原信引用…'
            : frame.step === 'tool_error' ? '工具未成功，正在调整查询…' : '正在思考 · 第 ' + frame.turn + ' 轮'
          break
        case 'citation': parts.value.push(-1); break
        case 'delta': {
          const el = feed.value
          const answerBottom = () => answerElement.value?.getBoundingClientRect().bottom ?? 0
          const follow = el && (!text.value || answerBottom() <= el.getBoundingClientRect().bottom + 50)
          if (!text.value) latestQuestion.value?.scrollIntoView({ block: 'start' })
          const last = parts.value.at(-1)
          if (typeof last === 'string') parts.value[parts.value.length - 1] = last + frame.text
          else parts.value.push(frame.text)
          text.value += frame.text
          progress.value = '正在整理回答…'
          if (follow) void nextTick(() => {
            el.scrollTop += Math.max(0, answerBottom() - el.getBoundingClientRect().bottom + 24)
          })
          break
        }
        case 'usage': usage.value = frame; break
        case 'coverage': pendingCoverage = frame; break
        case 'sources': pendingSources = frame.items; break
        case 'done':
          draftLinks.value = frame.drafts ?? draftLinks.value
          pinned.value = undefined
          editing.value = undefined
          parts.value = frame.parts ?? []
          inlineCards.value = frame.cards ?? []
          if (frame.turn_id) {
            if (ignoreMemory.value && frame.requests) longMemoryNote.value = '本轮未加载长期记忆'
            ignoreMemory.value = false
            current.value = { id: frame.turn_id, drafts: draftLinks.value, history_bytes: frame.history_bytes ?? 0,
              question: asked.value, answer: frame.text, parts: frame.parts, cards: frame.cards ?? [], usage: usage.value }
            retry = undefined
          }
          text.value = frame.text
          sources.value = pendingSources
          coverage.value = pendingCoverage
          notes.value = frame.requests ? frame.requests + ' 次模型请求 · ' + frame.tools + ' 次工具调用' : '已恢复上次提交的回答'
          break
        case 'error':
          clearParts()
          text.value = ''
          error.value = frame.message
          setup.value = ['permission', 'auth'].includes(frame.code)
      }
    }, follow, { selected_draft: editing.value })
  } catch (cause) {
    if (active === request) {
      clearParts()
      text.value = ''
      error.value = cause instanceof ChatServiceError ? cause.message : '连接中断，未自动重发。请检查本机服务。'
    }
  } finally {
    if (active === request) {
      busy.value = false
      active = undefined
      if (error.value && !question.value) question.value = asked.value
    }
  }
}
function submitKey(event: KeyboardEvent) {
  if (!event.shiftKey && !event.isComposing) {
    event.preventDefault()
    void send()
  }
}
</script>

<template>
  <dialog ref="dialog" class="chat" aria-label="AI 问答" @cancel.prevent="back">
    <header>
      <button v-if="original" class="icon" aria-label="返回回答" @click="back"><ArrowLeft/></button>
      <Sparkles v-else class="accent"/>
      <h2>{{ original ? '原邮件' : cloudDemo ? 'DeepSeek · 模拟邮箱' : practice ? '离线模拟问答' : 'AI 问答' }}</h2>
      <select v-if="!original" v-model="scope" :disabled="busy || !!conversation || browsing || paging" @change="reset" aria-label="查询范围">
        <option :value="null">全部邮箱</option>
        <option v-for="box in boxes" :key="box.id" :value="box.id">{{ box.email }}</option>
      </select>
      <button class="icon ml-auto shrink-0" aria-label="关闭问答" @click="emit('close')"><X/></button>
    </header>
    <div v-if="!original" class="memory">
      <button type="button" :disabled="paging" @click="toggleList">
        <ArrowLeft v-if="browsing"/><History v-else/>{{ browsing ? '返回问答' : '历史会话' }}
      </button>
      <span v-if="browsing">本地问答记录</span>
      <button v-if="conversation && !browsing" type="button" :disabled="busy || paging" @click="newConversation">新会话</button>
      <label v-if="!browsing"><input v-model="compact" type="checkbox" :disabled="busy || paging"/> 长对话自动摘要</label>
      <label v-if="!browsing" title="本轮不加载记忆，也不参与后续整理，历史问答仍会保留"><input v-model="ignoreMemory" type="checkbox" :disabled="busy || paging"/> 本轮忽略长期记忆</label>
      <button v-if="hasSummary && !browsing" type="button" :disabled="busy || paging" @click="removeSummary">清除摘要</button>
      <small v-if="browsing">打开会话后可继续对话。查看记录不会调用模型。</small>
      <small v-else-if="compact">{{ practice ? '离线模拟摘要，仅演示流程。' : '问答和摘要在本机明文保存。达到 32K Token 先清理旧工具正文，超过 48K Token 再整理较早对话为摘要（保留最近约 12K Token 原文）。模型可按需回查本会话已摘要的问答片段，可能额外计费。' }} 关闭后停止使用摘要和回查。</small>
      <small v-else>{{ practice ? '练习记录仅保存在本机，历史会话中有 3 个初始示例。' : '问答明文保存在本地。按时间从近到远带入最多 48K Token 完整问答。可从历史会话继续。' }}</small>
      <small v-if="!browsing && ignoreMemory">本轮跳过记忆加载，历史问答或摘要里仍可能提及这些信息。</small>
      <small v-if="conversation && conversation.account_ids.length !== ids.length">仅使用创建时授权的 {{ conversation.account_ids.length }} 个邮箱</small>
    </div>
    <ConversationList v-if="browsing" :selected="conversation?.conversation_id" :busy="busy"
      @create="newConversation" @open="restore" @removed="removed"/>
    <EmailReader v-if="original" :message="original" :revision="0" keyword="" :allow-ai="false" @refresh="back"/>
    <div v-show="!original && !browsing" ref="feed" class="feed">
      <div v-if="!asked" class="intro">
        <Sparkles class="mark"/>
        <h3>今天要查信还是写信？</h3>
        <p class="muted">可直接查信并起草回复。AI 只保存本机草稿，发送须由你核对确认。</p>
        <button v-for="example in examples" :key="example" @click="question = example; input?.focus()">
          {{ example }}<ChevronRight/>
        </button>
      </div>
      <template v-else>
        <button v-if="more" class="earlier" :disabled="paging || busy" @click="earlier">
          {{ paging ? '正在加载…' : '查看更早的问答' }}
        </button>
        <article v-for="turn in history" :key="turn.id" class="prior">
          <p class="question">{{ turn.question }}</p>
          <p v-if="turn.parts?.length" class="answer"><InlineAnswer :parts="turn.parts" :cards="turn.cards" :can-pin="!busy"
            @open="openMail" @pin="(ordinal, source) => pin(turn.id, ordinal, source)"/></p>
          <p v-else class="answer">{{ turn.answer }}</p>
          <AnswerCards v-if="!turn.parts?.length" :cards="turn.cards" :disabled="busy" @open="openMail"
            @pin="(ordinal, source) => pin(turn.id, ordinal, source)"/>
          <ChatDraftCard v-for="link in turn.drafts" :key="link.draft_id" :link="link" :disabled="busy"
            :revision="draftRevision[link.draft_id] ?? 0" @open="openDraft" @modify="modify" @changed="refreshDraft"/>
          <TokenUsage v-if="turn.usage && !practice" :usage="turn.usage"/>
        </article>
        <p ref="latestQuestion" class="text-right text-xs muted mb-2">{{ askedScope }}</p>
        <p class="question">{{ asked }}</p>
        <p v-if="parts.length || text" ref="answerElement" class="answer">
          <InlineAnswer v-if="parts.length" :parts="parts" :cards="inlineCards" :can-pin="!busy"
            @open="openMail" @pin="(ordinal, source) => pin(current?.id ?? 0, ordinal, source)"/>
          <template v-else>{{ text }}</template>
        </p>
        <ChatDraftCard v-for="link in draftLinks" :key="link.draft_id" :link="link" :disabled="busy"
            :revision="draftRevision[link.draft_id] ?? 0" @open="openDraft" @modify="modify" @changed="refreshDraft"/>
        <AnswerCards v-if="current && !parts.length" :cards="current.cards" :disabled="busy" @open="openMail"
          @pin="(ordinal, source) => pin(current?.id ?? 0, ordinal, source)"/>
        <details v-if="activities.length" class="stats trace" open>
          <summary>执行记录（{{ activities.length }}）</summary>
          <div v-for="(item, i) in activities" :key="i" class="record">
            <Sparkles v-if="item.kind === 'skill' || item.kind === 'batch'"/><MailOpen v-else-if="item.kind === 'read'"/><Search v-else/>
            <div>{{ describe(item) }}
              <template v-if="item.kind === 'search' && item.page === 1">
                <span v-if="item.missing"> · {{ item.missing }} 封候选邮件缺少正文</span>
                <span v-if="item.unsynced"> · {{ item.unsynced }} 个邮箱未同步</span>
                <span v-if="item.inactive"> · {{ item.inactive }} 个邮箱非活跃</span>
              </template>
            </div>
          </div>
        </details>
        <details v-if="usage?.rounds?.length" class="stats trace">
          <summary>按主模型请求查看（{{ usage.rounds.length }} 轮）</summary>
          <p v-for="round in usage.rounds" :key="round.turn">
            第 {{ round.turn }} 轮 · {{ describeRound(round) }}
          </p>
        </details>
        <details v-if="coverage?.analysis_calls?.length" class="stats trace">
          <summary>批量分析参数（{{ coverage.analysis_calls.length }} 次）</summary>
          <div v-for="entry in coverage.analysis_calls" :key="entry.call" class="my-2 break-all">
            <strong>第 {{ entry.turn }} 轮 · 第 {{ entry.call }} 次{{ entry.kind === 'page' ? '续取' : '分析' }}</strong>
            <span v-if="entry.group"> · 候选组 {{ entry.group }}</span>
            <span v-if="entry.candidates != null"> · {{ entry.candidates }} 封</span>
            <span v-if="entry.status !== 'ok'"> · {{ entry.status === 'invalid' ? '参数无效' : '未成功' }}</span>
            <p v-if="entry.arguments.search_refs">search_refs = {{ entry.arguments.search_refs }}</p>

            <p v-if="entry.arguments.criteria" class="whitespace-pre-wrap">criteria = {{ entry.arguments.criteria }}</p>
            <p v-if="entry.arguments.cursor">cursor = {{ entry.arguments.cursor }}</p>
            <p>新增 {{ entry.requests }} 次批量请求<span v-if="entry.remaining"> · 剩余 {{ entry.remaining }} 条摘要</span></p>
          </div>
        </details>
        <p v-if="longMemoryNote" class="muted">{{ longMemoryNote }}</p>
        <p v-if="memoryNote" class="muted">{{ memoryNote }}</p>
        <p v-if="busy" class="working" role="status"><LoaderCircle class="animate-spin"/>{{ progress }}</p>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <p v-if="setup && cloudDemo" class="error">请在正式版检查 DeepSeek 配置。</p>
        <button v-else-if="setup" class="retry" @click="emit('settings')">打开 AI 模型设置</button>
        <div v-if="coverage" class="stats">
          <p v-if="!coverage.searches.length">本次未检索邮件</p>
          <p v-for="(s, i) in activities.length ? [] : coverage.searches" :key="i">
            第 {{ i+1 }} 次检索 · {{ s.total ? '命中 ' + s.total + ' 封' + (s.shown ? '，已列出 ' + s.shown + ' 封' : '，未请求预览') : '未命中' }}
            <span v-if="s.missing"> · {{ s.missing }} 封候选邮件缺少正文</span>
            <span v-if="s.unsynced"> · {{ s.unsynced }} 个邮箱未同步</span>
            <span v-if="s.inactive"> · {{ s.inactive }} 个邮箱非活跃</span>
          </p>
          <p v-for="(a, i) in coverage.analyses" :key="'analysis-' + i">
            <template v-if="a.route === 'direct'">主模型直读 · 候选 {{ a.candidates }} 封 · 已提供 {{ a.body.success }} 封正文 · 不可用 {{ a.unfinished }} 封</template>
            <template v-else>批量分析 · 覆盖 {{ a.candidates ? ((a.candidates - a.unfinished) * 100 / a.candidates).toFixed(1) + '%' : '无候选' }} · 去重候选 {{ a.candidates }} 封
            · 正文核实 {{ a.body.success }} 封 · 排除 {{ a.body.excluded }} 封 · 符合 {{ a.matches }} 封 · 待核实 {{ a.uncertain }} 封
            · 未完成 {{ a.unfinished }} 封 · {{ a.requests }} 次批量请求</template>
          </p>
          <p v-if="coverage.batch_peak">本轮批量请求并发峰值 {{ coverage.batch_peak }} · 执行记录按完成时间显示</p>
          <p v-if="coverage.skipped_tools">工具额度已用完，另有 {{ coverage.skipped_tools }} 次调用未执行。回答仅基于已获取的资料。</p>
          <p>去重后返回 {{ coverage.listed }} 封{{ coverage.analyses?.length ? '邮件' : '预览' }} · 已读取 {{ coverage.read }} 封正文
            <span v-if="coverage.excluded"> · {{ coverage.excluded }} 个邮箱未授权</span>
            <span v-if="coverage.errors"> · {{ coverage.errors }} 次工具调用失败</span>
            <span v-if="coverage.unavailable"> · {{ coverage.unavailable }} 封原信已失效</span>
          </p>
          <p>{{ notes }}</p>
        </div>

        <TokenUsage v-if="usage && !busy && !practice" :usage="usage" :interrupted="!!error"/>
        <details v-if="sources.length" :open="sources.length <= 5">
          <summary>本次检索的原邮件（{{ sources.length }}）</summary>
          <button v-for="item in sources" :key="item.id" class="source" @click="openMail(item)">
            <MailOpen v-if="item.read"/><Mail v-else/>
            <span class="truncate">{{ item.subject }}<small class="block truncate muted">{{ item.sender }}</small></span>
            <small class="ml-auto shrink-0">{{ item.read ? '已读正文' : '仅预览' }}</small><ChevronRight/>
          </button>
        </details>
      </template>
    </div>
    <form v-show="!original && !browsing" @submit.prevent="send">
      <p v-if="sourceError" class="error" role="alert">{{ sourceError }}</p>
      <p v-if="!boxes.length">请先绑定邮箱并在 AI 模型设置中授权。</p>
      <button v-if="pinned" type="button" class="pinned truncate" :disabled="busy" @click="pinned = undefined">
        追问第 {{ pinned.ordinal }} 封 · {{ pinned.source.subject }} ×
      </button>
      <button v-if="editing" type="button" class="pinned" :disabled="busy" @click="editing = undefined">
        已选草稿 · 点击取消 ×
      </button>
      <div class="compose">
        <textarea ref="input" v-model="question" maxlength="4000" rows="2" aria-label="邮件问题"
          placeholder="查信、起草回复，或继续改稿" @keydown.enter="submitKey"/>
        <button v-if="busy" type="button" class="stop" @click="stop"><Square/>停止生成</button>
        <button v-else class="primary" :disabled="paging || !question.trim() || !ids.length" aria-label="发送问题"><ArrowUp/></button>
      </div>
      <small v-if="cloudDemo" class="muted">真实 DeepSeek 将收到问题及按需读取的虚构邮件，调用会产生费用。请勿输入私人信息。</small>
      <small v-else-if="practice" class="muted">离线练习 · 按关键词模拟回答，不连接邮箱或云模型。可试试「第二封几点？」</small>
      <small v-else class="muted">模型会收到问题、邮件预览及按需读取的完整正文，可能产生费用。回答请核对原信。</small>
    </form>
  </dialog>
  <DraftEditor v-if="editor" :draft-id="editor.draftId" :original="editor.original"
    :boxes="boxes" :account="null" :ai="false" :practice="practice" :cloud-demo="cloudDemo"
    :local="!practice && !cloudDemo" @close="closeEditor"/>
</template>

<style scoped>
.memory { padding: 10px 20px; border-bottom: 1px solid var(--line); font-size: 14px; }
.memory label { display: inline-block; margin-right: 12px; }
.memory input { accent-color: var(--accent); }
.memory small { display: block; color: var(--muted); margin-top: 4px; }
.memory button, .earlier { display: flex; align-items: center; gap: 5px; color: var(--accent); }
.memory button { float: right; margin-left: 14px; }
.memory button .lucide { height: 16px; width: 16px; }
.earlier { margin: 0 auto 16px; font-size: 14px; }
.pinned { max-width: 100%; padding: 6px 10px; background: #e4f4ed; color: var(--accent); border-radius: 8px; margin-bottom: 8px; }
.prior { padding-bottom: 8px; margin-bottom: 20px; border-bottom: 1px solid var(--line); }
.chat { margin: 0 0 0 auto; background: white; color: inherit; width: min(580px, 100vw);
  height: 100dvh; max-width: 100vw; max-height: 100dvh; padding: 0; border: 0; box-shadow: -8px 0 36px #103d3124; }
.chat[open] { display: flex; flex-direction: column; }
.chat::backdrop { background: #0f342f38; }
h2 { font-size: 17px; font-weight: 650; flex-shrink: 0; }
select { font-size: 13px; min-width: 0; max-width: 54%; background: #eff6f3; border-radius: 8px; padding: 7px; }
.accent, .working, .source .lucide { color: var(--accent); }
.feed { flex: 1; min-height: 0; overflow: auto; overflow-wrap: anywhere; padding: 22px; }
.intro { margin: min(12vh,100px) auto 0; max-width: 410px; }
.mark { padding: 11px; width: 46px; height: 46px; border-radius: 14px; color: var(--accent); background: #ddf2e8; }
h3 { font-weight: 650; font-size: 23px; margin: 14px 0 4px; }
.intro p { margin-bottom: 24px; }
.intro button, .source, .working, .compose, .stop { display: flex; align-items: center; gap: 10px; }
.intro button, .source { width: 100%; text-align: left; padding: 13px; border: 1px solid var(--line); border-radius: 12px; margin-top: 10px; }
.intro button { justify-content: space-between; }
.intro button:hover, .source:hover { background: #f1f8f5; }
.question, .answer { white-space: pre-wrap; line-height: 1.8; }
.question { background: #e4f4ed; border-radius: 16px 16px 3px 16px; width: fit-content; max-width: 86%; margin-left: auto; padding: 10px 15px; }
.answer { margin: 24px 0; font-size: 15px; }
.stats { font-size: 13px; background: #f5f8f7; color: var(--muted); padding: 12px; border-radius: 10px; margin: 16px 0; }
.record { display: flex; gap: 8px; margin-top: 9px; line-height: 1.6; }
.record .lucide { flex: none; width: 15px; height: 15px; margin-top: 3px; color: var(--accent); }
.trace summary { color: var(--accent); }
.stats span, .error { color: #99421e; }
.error, .working { margin-top: 18px; }
summary { cursor: pointer; font-weight: 600; }
form { padding: 14px 20px 18px; border-top: 1px solid var(--line); }

.compose { border-radius: 14px; border: 1px solid #afcfc5; padding: 12px; margin-bottom: 7px; align-items: end; }
.compose:focus-within { box-shadow: 0 0 0 3px #e1f3ed; }
textarea { flex: 1; min-width: 0; outline: none; resize: none; }
.primary { padding: 9px; border-radius: 50%; }
.stop { background: #f9efeb; color: #944022; border-radius: 9px; padding: 9px; font-size: 13px; }
.stop .lucide { width: 13px; height: 13px; }
</style>
