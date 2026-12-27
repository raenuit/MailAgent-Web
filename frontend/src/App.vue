<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import DraftBox from './components/DraftBox.vue'
import DraftEditor from './components/DraftEditor.vue'
import { FilePenLine, PenLine, Reply } from '@lucide/vue'
import FileCard from './components/FileCard.vue'
import MailFiles from './components/MailFiles.vue'
import { files, operate, size, type Attachment } from './api/files'
import { Paperclip, FileText, Download, CheckCircle2, Search, Info, Inbox, Mail, ChevronLeft, ChevronRight, RefreshCw, MailOpen,
  NotebookText, Ellipsis, Trash2, CircleAlert, Monitor, Menu, X, Sparkles, ArrowLeft, MailPlus, Plus, CircleCheck } from '@lucide/vue'
import { emptyQuery, type MailQuery, getEmail, accounts, emails, type Account, type EmailPage, type Message } from './api/emails'
import { useMailboxSync } from './useMailboxSync'
import MailSearch from './components/MailSearch.vue'
import EmailRow from './components/EmailRow.vue'
import RemoveMailbox from './components/RemoveMailbox.vue'
import BindMailbox from './components/BindMailbox.vue'
import ChatPanel from './components/ChatPanel.vue'
import MemoryManager from './components/MemoryManager.vue'
import ModelSettings from './components/ModelSettings.vue'
import EmailReader from './components/EmailReader.vue'
import PaperPlane from './components/PaperPlane.vue'
import PaneDivider from './components/PaneDivider.vue'

const viewport = ref(window.innerWidth)
const updateViewport = () => { viewport.value = window.innerWidth }
onMounted(() => window.addEventListener('resize', updateViewport))
onBeforeUnmount(() => window.removeEventListener('resize', updateViewport))

function preference(key: string) {
  try {
    const value = Number(localStorage.getItem(key))
    if (Number.isFinite(value) && value > 0) return value
  } catch { /* 浏览器禁用本地存储时，仍可在当前页面调整。 */ }
}

const sidebar = ref(preference('mailagent.sidebar'))
const inboxWidth = ref(preference('mailagent.inbox'))
const compact = ref(preference('mailagent.compactInbox'))
const desktop = computed(() => viewport.value > 960)
const sideMax = computed(() => Math.min(440, viewport.value - 300 - 320))
const sideWidth = computed(() => {
  if (!desktop.value) return 0
  const initial = Math.min(290, Math.max(216, viewport.value * 0.18))
  return Math.round(Math.min(sideMax.value, Math.max(190, sidebar.value ?? initial)))
})
const listMax = computed(() => viewport.value - sideWidth.value - 320)
const listWidth = computed(() => {
  const preferred = desktop.value
    ? inboxWidth.value ?? Math.min(490, Math.max(335, viewport.value * 0.3))
    : compact.value ?? viewport.value * 0.45
  return Math.round(Math.max(300, Math.min(listMax.value, preferred)))
})

function resize(pane: string, width?: number) {
  if (pane === 'sidebar') sidebar.value = width
  else if (pane === 'inbox') inboxWidth.value = width
  else compact.value = width
}

const boxes = ref<Account[]>([])
const composing = ref<{ original?: Message, draftId?: string, ai: boolean }>()
const draftsOpen = ref(false)
const draftBox = ref<InstanceType<typeof DraftBox>>()
const draftReading = ref(false)
const draftAccount = ref<number | null>(null)

function showDrafts() {
  menu.value = false
  if (draftsOpen.value) { draftBox.value?.refresh(); return }
  selected.value = undefined
  file.value = undefined
  draftAccount.value = null
  draftReading.value = false
  draftsOpen.value = true
}

function editorClosed() {
  composing.value = undefined
  draftBox.value?.refresh()
}
const canBind = ref(false)
const practice = ref(false)
const cloudDemo = ref(false)
const showSettings = ref(false)
const showMemory = ref(false)
const chatOpen = ref(false)
const adding = ref(false)
const actionsFor = ref<number>()
const removing = ref<Account>()
const removalNotice = ref('')


function leaveRow(event: FocusEvent) {
  if (!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node | null)) actionsFor.value = undefined
}

async function onRemoved(box: Account, warning: string) {
  removing.value = undefined
  removalNotice.value = box.email + ' 已从本机移除。' + warning
  batchIds.value.delete(box.id)
  forget(box.id)
  boxes.value = boxes.value.filter(b => b.id !== box.id)
  list.value = []
  await load(1, account.value === box.id || library.value ? null : account.value)
}
const bound = ref<Account>()
const account = ref<number | null>(null)
const data = ref<EmailPage>({ page: 1, page_size: 20, total: 0, items: [] })
const selected = ref<Message>()
const library = ref(false)
const file = ref<Attachment>()
const list = ref<Attachment[]>([])
const fileTotal = ref(0)
const filePage = ref(1)
const search = ref('')
const filters = ref({ ...emptyQuery })
const filtering = computed(() => Object.values(filters.value).some(Boolean))
function applyFilters(next: MailQuery) {
  filters.value = next
  void load(1)
}
const popup = ref<Message>()
const dialog = ref<HTMLDialogElement>()
const sourceError = ref(false)

async function showFiles(page = 1) {
  draftsOpen.value = false
  pending?.abort()
  const request = pending = new AbortController()
  library.value = true
  menu.value = false
  selected.value = undefined
  file.value = undefined
  loading.value = true
  failed.value = false
  try {
    const result = await files(request.signal, page, search.value.trim())
    if (pending !== request) return
    fileTotal.value = result.total
    list.value = result.items
    filePage.value = page
  } catch {
    if (pending === request) failed.value = true
  } finally {
    if (pending === request) loading.value = false
  }
}

function pick(item: Attachment, inspect = false) {
  selected.value = undefined
  file.value = item
  sourceError.value = false
  if (!inspect) void operate(item, item.auto ? 'open' : item.local ? 'folder' : 'download')
}

async function source(item: Attachment) {
  const request = new AbortController()
  try {
    const mail = await getEmail(item.email_id, request.signal)
    if (file.value === item) selected.value = mail
  } catch { if (file.value === item) sourceError.value = true }
}

function back() {
  if (draftsOpen.value) { draftBox.value?.back(); return }
  if (selected.value) selected.value = undefined
  else file.value = undefined
}

function showPopup(item: Message) {
  popup.value = item
  dialog.value?.showModal()
}
const loading = ref(true)
const failed = ref(false)
const menu = ref(false)
const pages = computed(() => Math.ceil(data.value.total / data.value.page_size))
const current = computed(() => boxes.value.find(b => b.id === account.value))
let pending: AbortController | undefined
const bodyRevision = ref(0)
const { jobs, active, busy, start, forget } = useMailboxSync(updateAfterSync)
const syncing = computed(() => account.value === null ? active.value.length > 0 : busy(account.value))
const visibleJobs = computed(() => boxes.value.flatMap(box => {
  const job = jobs.get(box.id)
  return job && (account.value === null || account.value === box.id) ? [job] : []
}))
const batchIds = ref(new Set<number>())
const allBusy = computed(() => active.value.some(job => batchIds.value.has(job.box.id))
  || boxes.value.every(box => busy(box.id)))
let refreshTimer: number | undefined
let refreshSequence = 0

function syncMailboxes(targets: Account[], full = false) {
  if (!canBind.value || !targets.length) return
  bound.value = undefined
  start(targets, full)
}

function syncAll(opening = false) {
  if (!canBind.value || !boxes.value.length || allBusy.value) return
  batchIds.value = new Set(boxes.value.map(box => box.id))
  start(boxes.value, false, opening)
}

function updateAfterSync(id: number, finished: boolean, opening: boolean) {
  if (finished) batchIds.value.delete(id)
  if (selected.value?.email_account_id === id) bodyRevision.value++
  if (library.value || (account.value !== null && account.value !== id)) return
  if ((!finished || opening) && (filtering.value || selected.value || data.value.page !== 1)) return
  // 同一批邮箱接近同时完成时，只读一次当前列表。切换视图后丢弃旧结果。
  window.clearTimeout(refreshTimer)
  const view = pending
  const sequence = ++refreshSequence
  refreshTimer = window.setTimeout(async () => {
    if (!view || view !== pending || loading.value || failed.value || library.value) return
    try {
      const fresh = await emails(data.value.page, account.value, view.signal, filters.value)
      if (pending !== view || sequence !== refreshSequence) return
      data.value = fresh
      if (selected.value) selected.value = fresh.items.find(item => item.id === selected.value?.id) ?? selected.value
    } catch { /* 断网时保留已显示的本地邮件。 */ }
  }, 150)
}

async function load(page = 1, id = account.value, searchId?: string) {
  draftsOpen.value = false
  library.value = false
  file.value = undefined
  bound.value = undefined
  menu.value = false
  pending?.abort()
  const request = pending = new AbortController()
  const timer = setTimeout(() => request.abort(), 10000)
  loading.value = true
  failed.value = false
  selected.value = undefined
  account.value = id
  try {
    const { list, canBind: allowed, practice: offline, cloudDemo: live } = await accounts(request.signal)
    if (id !== null && !list.some(b => b.id === id)) {
      id = null
      searchId = undefined
      page = 1
    }
    let result = await emails(page, id, request.signal, filters.value, searchId)
    if (page > 1 && !result.items.length) result = await emails(1, id, request.signal, filters.value, result.search_id)
    if (pending !== request) return
    boxes.value = list
    canBind.value = allowed
    practice.value = offline
    cloudDemo.value = live
    account.value = id
    data.value = result
  } catch {
    if (pending === request) failed.value = true
  } finally {
    clearTimeout(timer)
    if (pending === request) loading.value = false
  }
}

async function onBound(box: Account) {
  adding.value = false
  await load(1, box.id)
  if (!failed.value && account.value === box.id) bound.value = box
}

// 只在整个页面初始化时收信。翻页、搜索、切换邮箱都会调用 load()。
onMounted(async () => {
  await load()
  if (!canBind.value || failed.value) return
  syncAll(true)
})
onBeforeUnmount(() => {
  pending?.abort()
  window.clearTimeout(refreshTimer)
})
</script>

<template>
  <main :class="{ open: menu, reading: draftsOpen ? draftReading : selected || file }"
    :style="{ '--sidebar': sideWidth + 'px', '--list': listWidth + 'px' }"
    @keydown.esc="menu = false; back()">
    <button v-if="menu" class="shade" aria-label="收起侧栏" @click="menu = false"></button>
    <aside class="flex flex-col">
      <div class="brand flex items-center gap-3">
        <svg width="36" height="36" viewBox="0 0 36 36" aria-hidden="true">
          <rect width="36" height="36" rx="11" fill="#197565"/>
          <path d="M7 11 18 20 29 11v14H7Z" fill="#fff"/>
          <path d="m7 25 9-8 2 3 2-3 9 8" fill="#b3e6cd"/>
          <path d="m10 10 8 7 8-7" fill="#f6cf78"/>
        </svg>
        MailAgent
        <button class="mobile icon ml-auto" aria-label="关闭菜单" @click="menu = false"><X/></button>
      </div>
      <button class="primary mx-4 mb-2 flex items-center justify-center gap-2"
        @click="menu = false; composing = { ai: false }"><PenLine/>写邮件</button>
      <nav aria-label="邮箱筛选" class="flex-1 overflow-auto">
        <button :aria-pressed="!draftsOpen && !library && account === null" @click="load(1, null)">
          <Inbox/> 全部邮箱
          <span v-if="!account && !loading && !failed && !filtering && !library" class="count ml-auto">{{ data.total }}</span>
        </button>
        <button :aria-pressed="draftsOpen" @click="showDrafts"><FilePenLine/> 草稿箱</button>
        <button :aria-pressed="!draftsOpen && library" @click="showFiles()"><Paperclip/> 全部附件
          <span v-if="library && !loading && !failed" class="count ml-auto">{{ fileTotal }}</span>
        </button>
        <button v-if="canBind || practice || cloudDemo" @click="menu = false; chatOpen = true"><Sparkles/> AI 问答</button>
        <div class="account-title flex items-center justify-between">
          <h2>我的邮箱</h2>
          <button v-if="canBind" class="icon" title="添加 QQ 邮箱" aria-label="添加 QQ 邮箱"
            :disabled="loading || failed" @click="adding = true"><Plus/></button>
          <span v-else-if="!failed && !loading">演示版</span>
        </div>
        <p v-if="!canBind && !failed && !loading" class="demo-info">{{ cloudDemo ? '虚构邮件 · 真实 DeepSeek，按调用计费' : practice ? '离线体验 · 虚构邮件和模拟问答' : '演示版不支持绑定真实邮箱' }}</p>
        <div v-if="!boxes.length && !loading && !failed" class="empty-account flex items-center gap-3">
          <Mail/> 尚未绑定邮箱
        </div>
        <div class="mailbox-row" v-for="box in boxes" :key="box.id"
          @focusout="leaveRow" @keydown.esc.stop="actionsFor = undefined">
          <button :title="box.email" :class="{ manageable: canBind }"
            :aria-pressed="!draftsOpen && !library && account === box.id" @click="actionsFor = undefined; load(1, box.id)">
            <Mail/><span class="truncate">{{ box.email }}</span>
          </button>
          <button v-if="canBind" class="icon mailbox-more" :aria-label="box.email + ' 更多操作'"
            title="更多操作" :aria-expanded="actionsFor === box.id"
            @click="actionsFor = actionsFor === box.id ? undefined : box.id"><Ellipsis/></button>
          <button v-if="canBind && actionsFor === box.id" class="remove-action"
            @click="actionsFor = undefined; removing = box"><Trash2/>移除邮箱账户</button>
        </div>
        <button v-if="canBind" class="future" @click="showSettings = true"><Sparkles/> AI 模型设置</button>
        <button class="muted" @click="menu = false; showMemory = true"><NotebookText/> 长期记忆</button>
      </nav>
      <footer class="flex items-center gap-2">
        <Monitor/> 本机服务
        <span class="ml-auto flex items-center gap-2" :class="{ offline: failed }">
          <i></i>{{ loading ? '检查中' : failed ? '异常' : '正常' }}
        </span>
      </footer>
    </aside>
    <PaneDivider v-if="desktop" pane="sidebar" label="邮箱导航" :width="sideWidth"
      :min="190" :max="sideMax" @resize="resize"/>

    <DraftBox v-if="draftsOpen" ref="draftBox" :boxes="boxes" v-model:account="draftAccount"
      @menu="menu = true" @reading="draftReading = $event" @compose="composing = $event">
      <PaneDivider v-if="viewport > 680" :key="String(desktop)"
        :pane="desktop ? 'inbox' : 'compactInbox'" label="草稿列表" :width="listWidth"
        :min="300" :max="listMax" @resize="resize"/>
    </DraftBox>
    <template v-else>
    <section v-if="library" class="list flex flex-col" aria-label="全部附件">
      <header>
        <button class="mobile icon" aria-label="打开菜单" @click="menu = true"><Menu/></button>
        <h1>全部附件</h1><span class="text-xs muted">{{ fileTotal }} 个</span>
        <button class="icon ml-auto" title="刷新附件" @click="showFiles(filePage)"><RefreshCw/></button>
      </header>
      <form class="filter flex items-center gap-2" @submit.prevent="showFiles()">
        <input v-model="search" type="search" class="min-w-0 flex-1 p-2" maxlength="120"
          placeholder="按文件名搜索" aria-label="按文件名搜索" @input="!search && showFiles()"/>
        <button class="icon" aria-label="搜索附件"><Search/></button>
      </form>
      <div v-if="loading || failed || !list.length" class="notice">
        <Paperclip/><h2>{{ loading ? '正在读取附件…' : failed ? '附件加载失败' : '没有找到附件' }}</h2>
        <button v-if="failed" class="retry" @click="showFiles()">重试</button>
        <p v-else-if="!loading && !search">选择邮箱并同步邮件后，附件会显示在这里。</p>
      </div>
      <div v-else :key="filePage" class="overflow-auto flex-1">
        <div v-for="item in list" :key="item.id" class="relative">
        <button class="row attachment-row w-full flex gap-3 text-left items-center"
          :aria-pressed="item.id === file?.id" :title="item.filename" @click="pick(item)">
          <FileText class="text-emerald-700"/>
          <span class="min-w-0 flex-1">
            <strong class="block truncate">{{ item.filename }}</strong>
            <span class="block truncate subject">{{ item.subject || '（无主题）' }}</span>
            <small class="block truncate">{{ size(item.size_bytes) }} · {{ new Date(item.received_at).toLocaleDateString('zh-CN') }} · {{ item.local ? '已下载' : item.auto ? '下载并打开' : '仅下载' }}</small>
          </span>
          <CheckCircle2 v-if="item.local" class="text-emerald-700"/><Download v-else class="muted"/>
        </button>
        <button class="icon absolute right-3 top-1/2 -translate-y-1/2" title="仅查看详情"
          :aria-label="'查看详情 ' + item.filename" @click="pick(item, true)"><Info/></button>
        </div>
      </div>
      <footer v-if="fileTotal > 20" class="flex items-center gap-3">
        第 {{ filePage }} 页，共 {{ Math.ceil(fileTotal / 20) }} 页
        <button class="icon ml-auto" aria-label="上一页" :disabled="filePage === 1" @click="showFiles(filePage-1)"><ChevronLeft/></button>
        <button class="icon" aria-label="下一页" :disabled="filePage*20 >= fileTotal" @click="showFiles(filePage+1)"><ChevronRight/></button>
      </footer>
    </section>
    <section v-else class="list flex flex-col" aria-label="收件箱">
      <header>
        <button class="mobile icon" aria-label="打开菜单" @click="menu = true"><Menu/></button>
        <h1>{{ filtering ? '搜索结果' : '收件箱' }}</h1>
        <span v-if="!failed && !loading" class="text-xs muted">{{ data.total }} 封</span>
        <button class="icon ml-auto" title="刷新本地列表" aria-label="刷新本地列表"
          :disabled="loading" @click="load(data.page)"><RefreshCw :class="{ 'animate-spin': loading }"/></button>
      </header>
      <MailSearch v-if="boxes.length" :filters="filters" :coverage="!loading && !failed ? data.coverage : undefined"
        @apply="applyFilters"/>
      <div v-if="current" class="filter flex flex-wrap items-center justify-between gap-2">
        <span class="truncate" :title="current.email">{{ current.email }}</span>
        <div v-if="canBind" class="flex items-center gap-3">
          <button class="sync-all" :disabled="syncing || loading || failed"
            title="首次核对全部邮件，以后只查新邮件，同时补齐缺失正文"
            @click="syncMailboxes([current])">{{ syncing ? (jobs.get(current.id)?.phase === 'queued' ? '排队中…' : '同步中…') : '同步' }}</button>
          <button class="full-check" :disabled="syncing || loading || failed"
            title="重新核对所有可见邮件编号，仅补缺，不删除本地邮件"
            @click="syncMailboxes([current], true)">强制全量检查</button>
        </div>
      </div>
      <div v-else-if="canBind && boxes.length" class="filter flex items-center justify-between gap-2">
        <span>全部邮箱 · {{ boxes.length }} 个</span>
        <button class="sync-all" :disabled="allBusy || loading || failed"
          title="同步所有邮箱，跳过正在同步的邮箱" @click="syncAll()">
          {{ allBusy ? '同步中…' : '同步全部' }}
        </button>
      </div>
      <div v-if="removalNotice" role="status" class="filter flex items-center justify-between gap-2">
        <span class="break-all">{{ removalNotice }}</span>
        <button class="icon shrink-0" aria-label="关闭移除提示" @click="removalNotice = ''"><X/></button>
      </div>
      <div v-if="visibleJobs.length" role="status" class="sync-notices filter">
        <div v-for="job in visibleJobs" :key="job.box.id" class="flex items-center justify-between gap-2">
          <span class="break-all" :class="{ 'text-amber-800': job.warning }">
            <strong v-if="!current">{{ job.box.email }} · </strong>{{ job.message }}
          </span>
          <button v-if="job.phase === 'done'" class="icon shrink-0" aria-label="关闭同步提示"
            @click="forget(job.box.id)"><X/></button>
        </div>
      </div>
      <div v-if="bound" role="status" class="success flex items-center gap-2">
        <CircleCheck/> 邮箱已绑定
        <button class="icon ml-auto" aria-label="关闭绑定提示" @click="bound = undefined"><X/></button>
      </div>
      <div v-if="loading || failed || !data.items.length" role="status" class="notice">
        <template v-if="loading">正在读取本地邮件…</template>
        <template v-else-if="failed">
          <CircleAlert/><h2>邮件加载失败</h2><p>请检查本机服务是否运行。</p>
          <button class="retry" @click="load()">重新加载</button>
        </template>
        <template v-else-if="!boxes.length">
          <MailPlus/><h2>还没有绑定邮箱</h2>
          <p>绑定 QQ 邮箱，验证收件箱访问权限。</p>
          <button v-if="canBind" class="primary mt-5" @click="adding = true">绑定 QQ 邮箱</button>
        </template>
        <template v-else-if="filtering"><Search/><h2>没有找到匹配的邮件</h2>
          <p>试试其他关键词或放宽筛选条件。</p>
          <button class="retry" @click="applyFilters({ ...emptyQuery })">清空条件</button>
        </template>
        <template v-else><Inbox/><h2>{{ syncing ? '正在同步' : '还没有本地邮件' }}</h2>
          <p v-if="!syncing">{{ current ? '点击「同步」导入收件箱邮件头和正文。' : '点击「同步全部」导入所有邮箱的邮件。' }}</p>
        </template>
      </div>
      <div v-else :key="account + ':' + data.page" class="overflow-auto flex-1">
        <EmailRow v-for="item in data.items" :key="item.id" :item="item"
          :keyword="filters.q" :active="item.id === selected?.id" @click="selected = item" @files="showPopup(item)"/>
      </div>
      <footer v-if="pages && !failed && !loading" class="flex items-center gap-3">
        <span>第 {{ data.page }} 页，共 {{ pages }} 页</span>
        <button class="icon ml-auto" aria-label="上一页" :disabled="data.page === 1" @click="load(data.page - 1, account, data.search_id)"><ChevronLeft/></button>
        <button class="icon" aria-label="下一页" :disabled="data.page >= pages" @click="load(data.page + 1, account, data.search_id)"><ChevronRight/></button>
      </footer>
    </section>

    <PaneDivider v-if="viewport > 680" :key="String(desktop)"
      :pane="desktop ? 'inbox' : 'compactInbox'" label="邮件列表" :width="listWidth"
      :min="300" :max="listMax" @resize="resize"/>
    <section class="reader flex flex-col" aria-label="阅读窗格">
      <header>
        <button v-if="selected || file" class="icon" aria-label="返回" @click="back"><ArrowLeft/></button>
        <MailOpen v-else/> {{ selected ? '阅读邮件' : library ? '附件详情' : '阅读窗格' }}
        <div v-if="selected" class="ml-auto flex items-center gap-1 text-sm text-[var(--accent)]">
          <button class="flex items-center gap-1 rounded-lg p-2 hover:bg-white"
            @click="composing = { original: selected, ai: false }"><Reply/>回复</button>
          <button v-if="canBind || practice || cloudDemo" class="flex items-center gap-1 rounded-lg bg-[#e3f2ec] p-2"
            @click="composing = { original: selected, ai: true }"><Sparkles/>AI 回复</button>
        </div>
      </header>
      <EmailReader v-if="selected" :key="selected.id" :message="selected" :keyword="library ? '' : filters.q"
        :allow-ai="canBind || practice || cloudDemo" :practice="practice" :revision="bodyRevision" @settings="showSettings = true"
        @refresh="library ? showFiles(filePage) : load(data.page)"/>
      <div v-else-if="file" class="overflow-auto p-6 break-all">
        <FileCard :file="file"/>
        <dl class="grid gap-2 mt-6 mb-6">
          <dt>原邮件</dt><dd>{{ file.subject || '（无主题）' }}</dd>
          <dt>发件人</dt><dd>{{ file.sender || '未知发件人' }}</dd>
          <dt>所属邮箱</dt><dd>{{ file.account_email }}</dd>
          <dt>收件时间</dt><dd>{{ new Date(file.received_at).toLocaleString('zh-CN') }}</dd>
          <dt>类型 · 传输大小</dt><dd>{{ file.content_type }} · {{ size(file.size_bytes) }}</dd>
        </dl>
        <button class="retry" @click="source(file)">查看原邮件</button>
        <p v-if="sourceError">原邮件不可用，请刷新列表。</p>
      </div>
      <div v-else-if="library" class="notice">
        <Paperclip/><h2>附件按需下载</h2><p>点击附件下载到本机。已缓存的文件会优先从本地读取。</p>
        <p>PDF、图片和文本可自动打开，其他文件请手动打开。</p>
      </div>
      <div v-else class="notice">
        <PaperPlane/>
        <h2>选择一封邮件</h2>
        <p>从左侧列表中选择邮件，在这里阅读正文。</p>
      </div>
    </section>
    </template>
  </main>
  <dialog ref="dialog" class="file-pop" aria-label="邮件附件" @close="popup = undefined"
    @click.self="dialog?.close()">
    <div class="p-5">
      <div class="flex items-center gap-2 mb-4">
        <span class="truncate muted">{{ popup?.subject || '（无主题）' }}</span>
        <button class="icon ml-auto shrink-0" aria-label="关闭附件" @click="dialog?.close()"><X/></button>
      </div>
      <MailFiles v-if="popup" :id="popup.id"/>
    </div>
  </dialog>
  <DraftEditor v-if="composing" :boxes="boxes" :draft-id="composing.draftId"
    :account="draftsOpen ? draftAccount : library ? null : account"
    :original="composing.original" :ai="composing.ai" :practice="practice" :cloud-demo="cloudDemo"
    :local="canBind" @close="editorClosed"/>
  <RemoveMailbox v-if="removing" :box="removing" @close="removing = undefined" @removed="onRemoved"/>
  <BindMailbox v-if="adding" @close="adding = false" @bound="onBound"/>
  <ChatPanel v-if="chatOpen" :cloud-demo="cloudDemo" :practice="practice" :boxes="boxes" :account="library ? null : account"
    @close="chatOpen = false" @settings="chatOpen = false; showSettings = true"/>
  <MemoryManager v-if="showMemory" :demo="practice || cloudDemo" @close="showMemory = false"/>
  <ModelSettings v-if="showSettings && canBind" :boxes="boxes" @close="showSettings = false"/>
</template>
