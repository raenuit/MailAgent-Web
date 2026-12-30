<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref } from 'vue'
import { ArrowUp, ChevronRight, LoaderCircle, Menu, Plug, Sparkles, Square, Wrench } from '@lucide/vue'
import TokenUsage from './TokenUsage.vue'
import PaperPlane from './PaperPlane.vue'
import LinkedAnswer from './LinkedAnswer.vue'
import EmailPreview from './EmailPreview.vue'
import DraftCard from './DraftCard.vue'
import {
  ask,
  cancelChat,
  ChatServiceError,
  createConversation,
  loadConversation,
  clearSummary,
  type Activity,
  type Conversation,
  type ConversationPage,
  type Coverage,
  type DraftRef,
  type EmailSource,
  type Follow,
  type McpStatus,
  type ModelRound,
  type Turn,
  type UsageReport,
} from '../api/chat'

const props = defineProps<{ mcpStatus: McpStatus | null }>()
const emit = defineEmits<{ settings: [], menu: [], conversationChanged: [id?: string] }>()

const input = ref<HTMLTextAreaElement>()
const feed = ref<HTMLDivElement>()
const latestQuestion = ref<HTMLElement>()
const question = ref('')
const asked = ref('')
const text = ref('')
const error = ref('')
const progress = ref('')
const activities = ref<Activity[]>([])
const conversation = ref<Conversation>()
const history = ref<Turn[]>([])
const current = ref<Turn>()
const more = ref(false)
const paging = ref(false)
const busy = ref(false)
const compact = ref(true)
const ignoreMemory = ref(false)
const hasSummary = ref(false)
const longMemoryNote = ref('')
const memoryNote = ref('')
const coverage = ref<Coverage>()
const usage = ref<UsageReport>()
const setup = ref(false)
const notes = ref('')
const currentSources = ref<EmailSource[]>([])
const currentDrafts = ref<DraftRef[]>([])
const preview = ref<EmailSource>()
const draftSaved = ref(false)

const examples = [
  '有哪些可用的邮箱账户？',
  '帮我查最近一周主题含「面试」的邮件。',
  '帮我看看最近的账单邮件，并算一下总金额。',
]

let active: AbortController | undefined
let pageRequest: AbortController | undefined
let runId = ''
let retry: { key: string, id: string } | undefined

function describeRound(round: ModelRound) {
  if (round.answer) return '生成最终回答'
  const names = round.finished ? round.requested : round.executed
  if (!names.length) return round.finished ? '未返回工具或回答' : '正在处理'
  const counts = new Map<string, number>()
  for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1)
  const parts = Array.from(counts, ([name, n]) => n > 1 ? name + ' × ' + n : name)
  if (round.finished && names.length !== round.executed.length)
    parts.push('提出 ' + names.length + ' 次，实际执行 ' + round.executed.length + ' 次')
  return parts.join(' · ')
}

function describe(item: Activity) {
  if (item.kind === 'skill') return '已加载技能 · ' + item.name
  if (item.kind === 'history') {
    const label = item.tool === 'list_conversations'
      ? '查看历史会话列表'
      : item.tool === 'search_history'
        ? '搜索历史记录'
        : '读取历史会话'
    return item.detail ? label + ' · ' + item.detail : label
  }
  if (item.kind === 'calculate') return item.detail ? '精确计算 · ' + item.detail : '精确计算'
  if (item.kind === 'mcp_search') return '搜索 MCP 工具 · ' + item.query
  if (item.kind === 'mcp_describe') return '查看 MCP 工具参数 · ' + item.tool
  return '调用 MCP 工具 · ' + item.tool
}

function reset() {
  stop()
  pageRequest?.abort()
  pageRequest = undefined
  ignoreMemory.value = false
  longMemoryNote.value = ''
  hasSummary.value = false
  compact.value = true
  memoryNote.value = ''
  paging.value = more.value = false
  activities.value = []
  coverage.value = undefined
  usage.value = undefined
  setup.value = false
  notes.value = ''
  draftSaved.value = false
  currentSources.value = []
  currentDrafts.value = []
  preview.value = undefined
  conversation.value = current.value = retry = undefined
  history.value = []
  asked.value = question.value = text.value = error.value = ''
  emit('conversationChanged', undefined)
  void nextTick(() => input.value?.focus())
}

async function restore(page: ConversationPage) {
  if (busy.value) return
  reset()
  conversation.value = { conversation_id: page.conversation_id }
  more.value = page.has_more
  hasSummary.value = page.has_summary
  history.value = page.turns.slice(0, -1)
  current.value = page.turns.at(-1)
  asked.value = current.value?.question ?? ''
  text.value = current.value?.answer ?? ''
  currentSources.value = current.value?.sources ?? []
  currentDrafts.value = current.value?.drafts ?? []
  emit('conversationChanged', page.conversation_id)
  await nextTick()
  latestQuestion.value?.scrollIntoView({ block: 'start' })
  input.value?.focus({ preventScroll: true })
}

function removed(id: string) {
  if (conversation.value?.conversation_id === id) reset()
}

async function earlier() {
  const before = history.value[0]?.id
  if (!before || !conversation.value || paging.value || busy.value) return
  const request = pageRequest = new AbortController()
  paging.value = true
  error.value = ''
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
      error.value = cause instanceof ChatServiceError ? cause.message : '未能读取更早的记录。'
  } finally {
    if (request === pageRequest) paging.value = false
  }
}

async function removeSummary() {
  if (busy.value || paging.value || !conversation.value ||
      !window.confirm('清除本地摘要并关闭自动摘要？完整问答仍保留。')) return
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

function stop() {
  if (!active) return
  if (runId) cancelChat(runId)
  active.abort()
  active = undefined
  busy.value = false
  text.value = ''
  if (!question.value) question.value = asked.value
  error.value = '已停止生成。'
}

async function send() {
  if (busy.value || paging.value || !question.value.trim()) return
  const request = active = new AbortController()
  if (current.value) {
    history.value.push(current.value)
    current.value = undefined
  }
  longMemoryNote.value = ''
  asked.value = question.value.trim()
  question.value = text.value = error.value = notes.value = runId = ''
  currentSources.value = []
  currentDrafts.value = []
  memoryNote.value = ''
  draftSaved.value = false
  progress.value = '正在检查模型配置…'
  coverage.value = undefined
  usage.value = undefined
  setup.value = false
  busy.value = true
  let pendingCoverage: Coverage | undefined
  activities.value = []
  void nextTick(() => latestQuestion.value?.scrollIntoView({ block: 'start' }))
  try {
    if (!conversation.value) {
      const created = await createConversation(request.signal)
      if (request !== active) return
      conversation.value = created
      emit('conversationChanged', created.conversation_id)
    }
    const key = JSON.stringify([asked.value, history.value.at(-1)?.id])
    if (retry?.key !== key) retry = { key, id: crypto.randomUUID().replaceAll('-', '') }
    const follow: Follow = {
      conversation_id: conversation.value.conversation_id,
      expected_last_turn_id: history.value.at(-1)?.id ?? null,
      request_id: retry.id,
      compact: compact.value,
      ignore_memory: ignoreMemory.value,
    }
    if (active !== request) return
    await ask(asked.value, request.signal, frame => {
      if (request !== active) return
      switch (frame.event) {
        case 'start': runId = frame.run_id; break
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
          text.value = ''
          progress.value = frame.step === 'compacting' ? '正在整理较早对话…'
            : frame.step === 'load_skill' ? '正在加载技能说明…'
            : frame.step === 'search_mcp_tools' ? '正在按需搜索 MCP 工具…'
            : frame.step === 'describe_mcp_tool' ? '正在按需查看 MCP 工具参数…'
            : frame.step === 'call_mcp_tool' ? '正在调用外部 MCP 邮箱工具…'
            : frame.step === 'calculate' ? '正在进行精确计算…'
            : frame.step === 'tool_error' ? '工具未成功，正在调整查询…'
            : '正在思考 · 第 ' + frame.turn + ' 轮'
          break
        case 'delta': {
          const el = feed.value
          const followBottom = el && el.scrollTop + el.clientHeight >= el.scrollHeight - 60
          if (!text.value) latestQuestion.value?.scrollIntoView({ block: 'start' })
          text.value += frame.text
          progress.value = '正在整理回答…'
          if (followBottom) void nextTick(() => { el.scrollTop = el.scrollHeight })
          break
        }
        case 'usage': usage.value = frame; break
        case 'coverage': pendingCoverage = frame; break
        case 'done':
          draftSaved.value = !!frame.draft_saved
          currentSources.value = frame.sources ?? []
          currentDrafts.value = frame.drafts ?? []
          if (frame.turn_id) {
            if (ignoreMemory.value && frame.requests) longMemoryNote.value = '本轮未加载长期记忆'
            ignoreMemory.value = false
            current.value = {
              id: frame.turn_id,
              history_bytes: frame.history_bytes ?? 0,
              question: asked.value,
              answer: frame.text,
              usage: usage.value,
              sources: currentSources.value,
              drafts: currentDrafts.value,
            }
            retry = undefined
            emit('conversationChanged', conversation.value?.conversation_id)
          }
          text.value = frame.text
          coverage.value = pendingCoverage
          notes.value = frame.requests
            ? frame.requests + ' 次模型请求 · ' + frame.tools + ' 次工具调用'
            : '已恢复上次提交的回答'
          break
        case 'error':
          text.value = ''
          error.value = frame.message
          setup.value = ['permission', 'auth'].includes(frame.code)
      }
    }, follow)
  } catch (cause) {
    if (active === request) {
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

defineExpose({ reset, restore, removed, busy })
</script>

<template>
  <section class="chat-pane flex flex-col" aria-label="AI 邮箱助手">
    <header>
      <button class="mobile icon" aria-label="打开菜单" @click="emit('menu')"><Menu/></button>
      <Sparkles class="accent"/>
      <h1>MCP 邮箱助手</h1>
      <span v-if="props.mcpStatus" class="mcp-badge ml-auto" :class="{ live: props.mcpStatus.connected }">
        <Plug :size="14"/>
        {{ props.mcpStatus.connected ? 'MCP 已连接 · ' + props.mcpStatus.tools.length + ' 工具' : 'MCP 待命（首问自动拉起）' }}
        <template v-if="props.mcpStatus.progressive"> · 渐进披露</template>
      </span>
    </header>

    <div class="toolbar">
      <label><input v-model="compact" type="checkbox" :disabled="busy || paging"/> 长对话自动摘要（64K 清理 / 96K 压缩）</label>
      <label title="本轮不加载记忆，也不参与后续整理"><input v-model="ignoreMemory" type="checkbox" :disabled="busy || paging"/> 本轮忽略长期记忆</label>
      <button v-if="hasSummary" type="button" :disabled="busy || paging" @click="removeSummary">清除摘要</button>
    </div>

    <div ref="feed" class="feed">
      <div v-if="!asked" class="intro">
        <PaperPlane/>
        <h2>连接你的 MCP 邮箱</h2>
        <p class="muted">本机不再缓存邮件正文；通过标准 MCP 协议按需调用 <code>mcp-email-server</code>，完整保留上下文压缩、长期记忆与安全门禁。</p>
        <div class="examples">
          <button v-for="example in examples" :key="example" @click="question = example; input?.focus()">
            {{ example }}<ChevronRight/>
          </button>
        </div>
      </div>
      <template v-else>
        <button v-if="more" class="earlier" :disabled="paging || busy" @click="earlier">
          {{ paging ? '正在加载…' : '查看更早的问答' }}
        </button>
        <article v-for="turn in history" :key="turn.id" class="prior">
          <p class="question">{{ turn.question }}</p>
          <LinkedAnswer :text="turn.answer" :sources="turn.sources" @open="preview = $event"/>
          <DraftCard v-for="draft in turn.drafts || []" :key="draft.account_name + ':' + draft.email_id" :draft="draft"/>
          <TokenUsage v-if="turn.usage" :usage="turn.usage"/>
        </article>
        <p ref="latestQuestion" class="question">{{ asked }}</p>
        <LinkedAnswer v-if="text" :text="text" :sources="currentSources" @open="preview = $event"/>
        <DraftCard v-for="draft in currentDrafts" :key="draft.account_name + ':' + draft.email_id" :draft="draft"/>
        <p v-if="draftSaved" class="draft-note">已通过 MCP 保存草稿（默认不会直接发送）。</p>

        <details v-if="activities.length" class="stats trace" open>
          <summary>工具执行记录（{{ activities.length }}）</summary>
          <div v-for="(item, i) in activities" :key="i" class="record">
            <Sparkles v-if="item.kind === 'skill'"/><Wrench v-else/>
            <div>{{ describe(item) }}</div>
          </div>
        </details>
        <details v-if="usage?.rounds?.length" class="stats trace">
          <summary>按主模型请求查看（{{ usage.rounds.length }} 轮）</summary>
          <p v-for="round in usage.rounds" :key="round.turn">
            第 {{ round.turn }} 轮 · {{ describeRound(round) }}
          </p>
        </details>
        <p v-if="longMemoryNote" class="muted note">{{ longMemoryNote }}</p>
        <p v-if="memoryNote" class="muted note">{{ memoryNote }}</p>
        <p v-if="busy" class="working" role="status"><LoaderCircle class="animate-spin"/>{{ progress }}</p>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <button v-if="setup" class="retry" @click="emit('settings')">打开 AI 模型设置</button>
        <div v-if="coverage" class="stats">
          <p>MCP 服务：{{ coverage.server || 'mcp-email-server' }} · 已开放 {{ coverage.tools ?? 0 }} 个工具
            <span v-if="coverage.errors"> · {{ coverage.errors }} 次工具调用失败</span>
          </p>
          <p v-if="notes">{{ notes }}</p>
        </div>
        <TokenUsage v-if="usage && !busy" :usage="usage" :interrupted="!!error"/>
      </template>
    </div>

    <form @submit.prevent="send">
      <div class="compose">
        <textarea ref="input" v-model="question" maxlength="4000" rows="2" aria-label="邮件问题"
          placeholder="问点什么，例如：帮我查最近三封未读邮件…" @keydown.enter="submitKey"/>
        <button v-if="busy" type="button" class="stop" @click="stop"><Square/>停止</button>
        <button v-else class="primary" :disabled="paging || !question.trim()" aria-label="发送问题"><ArrowUp/></button>
      </div>
      <small class="muted">默认仅开放只读与草稿工具（不发信、不删信、不改已读状态）。回答来源以主题、发件人和日期标识。</small>
    </form>
    <EmailPreview v-if="preview" :source="preview" @close="preview = undefined"/>
  </section>
</template>

<style scoped>
.chat-pane { background: #fbfdfc; height: 100dvh; }
.accent, .working { color: var(--accent); }
.mcp-badge { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted);
  background: #edf4f1; padding: 5px 10px; border-radius: 999px; white-space: nowrap; }
.mcp-badge.live { background: #d8f1e6; color: #126450; }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; padding: 8px 22px;
  border-bottom: 1px solid var(--line); font-size: 13px; color: var(--muted); background: #f6faf8; }
.toolbar input { accent-color: var(--accent); margin-right: 4px; }
.toolbar button { margin-left: auto; color: var(--accent); }
.feed { flex: 1; min-height: 0; overflow: auto; overflow-wrap: anywhere; padding: 24px max(24px, calc((100% - 760px) / 2)); }
.intro { max-width: 520px; margin: min(10vh, 72px) auto 0; text-align: center; }
.intro h2 { font-size: 23px; font-weight: 650; margin-bottom: 8px; }
.intro p { margin-bottom: 22px; line-height: 1.75; }
.examples { text-align: left; }
.examples button { width: 100%; display: flex; align-items: center; justify-content: space-between;
  gap: 10px; padding: 13px 16px; border: 1px solid var(--line); background: white; border-radius: 12px; margin-top: 10px; }
.examples button:hover { background: #f1f8f5; border-color: #b7d7cb; }
.prior { padding-bottom: 10px; margin-bottom: 22px; border-bottom: 1px solid var(--line); }
.question, .answer { white-space: pre-wrap; line-height: 1.8; }
.question { background: #e4f4ed; border-radius: 16px 16px 3px 16px; width: fit-content; max-width: 82%; margin-left: auto; padding: 10px 16px; }
.answer { margin: 18px 0; font-size: 15px; }
.draft-note { font-size: 13px; color: var(--accent); background: #e6f5ec; padding: 8px 12px; border-radius: 8px; margin-bottom: 12px; }
.earlier { display: block; margin: 0 auto 18px; color: var(--accent); font-size: 14px; }
.stats { font-size: 13px; background: #f3f7f5; color: var(--muted); padding: 12px; border-radius: 10px; margin: 14px 0; }
.record { display: flex; gap: 8px; margin-top: 8px; line-height: 1.5; }
.record .lucide { flex: none; width: 15px; height: 15px; margin-top: 3px; color: var(--accent); }
.trace summary { color: var(--accent); cursor: pointer; font-weight: 600; }
.stats span, .error { color: #99421e; }
.note { font-size: 13px; margin: 6px 0; }
.working { display: flex; align-items: center; gap: 8px; margin-top: 14px; }
.error { margin-top: 14px; }
form { padding: 14px max(22px, calc((100% - 760px) / 2)) 18px; border-top: 1px solid var(--line); background: white; }
.compose { display: flex; align-items: end; gap: 10px; border-radius: 14px; border: 1px solid #afcfc5; padding: 10px 12px; margin-bottom: 6px; }
.compose:focus-within { box-shadow: 0 0 0 3px #e1f3ed; }
textarea { flex: 1; min-width: 0; outline: none; resize: none; background: transparent; }
.primary { padding: 9px; border-radius: 50%; flex: none; }
.stop { display: flex; align-items: center; gap: 6px; background: #f9efeb; color: #944022; border-radius: 9px; padding: 8px 12px; font-size: 13px; flex: none; }
.stop .lucide { width: 13px; height: 13px; }
</style>
