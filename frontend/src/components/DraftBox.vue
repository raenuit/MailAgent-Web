<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ArrowLeft, Check, ChevronLeft, ChevronRight, Copy, FilePenLine, Menu, PenLine, RefreshCw, Reply, Trash2 } from '@lucide/vue'
import { getEmail, type Account, type Message } from '../api/emails'
import { deleteDraft, draftPage, DraftCollision, loadDraft, type DraftPage, type DraftPreview, type SavedDraft } from '../api/drafts'

const props = defineProps<{ boxes: Account[] }>()
const account = defineModel<number | null>('account', { required: true })
const emit = defineEmits<{ menu: [], reading: [boolean], compose: [target: { original?: Message, draftId?: string, ai: boolean }] }>()
const page = ref<DraftPage>({ total: 0, page: 1, page_size: 20, items: [] })
const pages = computed(() => Math.ceil(page.value.total / page.value.page_size))
const selected = ref<DraftPreview>()
const draft = ref<SavedDraft>()
const loading = ref(false), failed = ref(false), busy = ref(false), copied = ref(false)
const notice = ref(''), problem = ref('')
let pending: AbortController | undefined
let reading: AbortController | undefined

function back() {
  reading?.abort()
  selected.value = undefined
  draft.value = undefined
  copied.value = false
  problem.value = ''
  emit('reading', false)
}

async function open(item: DraftPreview) {
  back()
  selected.value = item
  emit('reading', true)
  if (item.unreadable) {
    problem.value = '无法解密，请使用创建草稿的 Windows 用户环境恢复。'
    return
  }
  const request = reading = new AbortController()
  try {
    const data = await loadDraft(item.id, request.signal)
    if (request.signal.aborted) return
    if (data.version !== item.version) {
      notice.value = '该草稿已更新，已重新加载。'
      await refresh()
      return
    }
    draft.value = data
  } catch (e) {
    if (!request.signal.aborted) problem.value = (e as Error).message
  }
}

async function refresh(number = page.value.page, keep = true) {
  pending?.abort()
  const request = pending = new AbortController()
  const wanted = keep ? selected.value?.id : undefined
  back()
  loading.value = true
  failed.value = false
  try {
    const result = await draftPage(number, account.value, request.signal)
    if (request.signal.aborted) return
    page.value = result
    const item = result.items.find(d => d.id === wanted)
    if (item) void open(item)
  } catch {
    if (!request.signal.aborted) failed.value = true
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}

function navigate(number: number) {
  notice.value = ''
  void refresh(number, false)
}

async function edit() {
  const data = draft.value
  if (!data || !reading) return
  const request = reading
  busy.value = true
  try {
    const original = data.original_email_id ? await getEmail(data.original_email_id, request.signal) : undefined
    if (!request.signal.aborted) emit('compose', { original, draftId: data.id, ai: false })
  } catch {
    if (!request.signal.aborted) problem.value = '无法读取关联原信，请刷新核对。仍可复制正文。'
  } finally { busy.value = false }
}

async function copy() {
  const current = draft.value
  if (!current) return
  try {
    await navigator.clipboard.writeText(current.content.body)
    if (draft.value === current) copied.value = true
  } catch { problem.value = '无法访问剪贴板，请手动复制。' }
}

async function remove() {
  const item = selected.value
  if (!item || busy.value) return
  const title = item.unreadable ? '无法解密的草稿' : item.subject || '无主题'
  if (!confirm('删除本机草稿「' + title + '」？删除后无法恢复，原邮件不受影响。')) return
  busy.value = true
  try {
    await deleteDraft(item)
    notice.value = '已删除本机草稿。'
    await refresh(page.value.page, false)
  } catch (e) {
    if (e instanceof DraftCollision) {
      notice.value = e.message
      await refresh()
    } else problem.value = '暂时无法确认删除结果，请刷新核对。'
  } finally { busy.value = false }
}

function address(id: number | null) {
  return props.boxes.find(b => b.id === id)?.email ?? '待选发件邮箱'
}
function time(value: string) {
  return new Date(value + 'Z').toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

defineExpose({ refresh, back })
watch(account, () => navigate(1))
onMounted(() => refresh())
onBeforeUnmount(() => { pending?.abort(); reading?.abort() })
</script>

<template>
  <section class="list flex flex-col" aria-label="草稿箱">
    <header>
      <button class="mobile icon" aria-label="打开菜单" @click="emit('menu')"><Menu/></button>
      <h1>草稿箱</h1><span v-if="!failed && !loading" class="muted text-xs">{{ page.total }} 封</span>
      <button class="icon ml-auto" aria-label="刷新草稿" title="刷新草稿" :disabled="busy || loading" @click="notice = ''; refresh()"><RefreshCw/></button>
    </header>
    <div class="filter flex items-center gap-3">
      <select v-model="account" aria-label="筛选草稿邮箱" class="flex-1 truncate py-2 min-w-0" :disabled="busy">
        <option :value="null">全部邮箱</option>
        <option v-for="box in boxes" :key="box.id" :value="box.id">{{ box.email }}</option>
      </select>
      <span class="text-xs">最近修改优先</span>
    </div>
    <p v-if="notice" class="success text-sm" role="status">{{ notice }}</p>
    <div v-if="loading || failed || !page.total" class="notice">
      <FilePenLine/>
      <h2>{{ loading ? '正在读取草稿…' : failed ? '草稿列表读取失败' : '这里还没有草稿' }}</h2>
      <button v-if="failed" class="retry" @click="refresh()">重新加载</button>
      <template v-else-if="!loading">
        <p>手写和 AI 起草的邮件都会保存在本机。</p>
        <button class="primary mt-4" @click="emit('compose', { ai: false })">写第一封邮件</button>
      </template>
    </div>
    <div v-else :key="page.page" class="overflow-auto flex-1">
      <button v-for="item in page.items" :key="item.id" class="row w-full flex gap-3 text-left"
        :aria-pressed="item.id === selected?.id" :disabled="busy" @click="notice = ''; open(item)">
        <span class="avatar shrink-0" :class="{ 'tone-3': item.is_reply }"><Reply v-if="item.is_reply"/><PenLine v-else/></span>
        <span class="flex-1 min-w-0">
          <span class="flex items-center gap-2"><strong class="truncate">{{ item.unreadable ? '无法解密的草稿' : item.subject || '（无主题）' }}</strong>
            <time class="ml-auto muted">{{ time(item.updated_at) }}</time></span>
          <span v-if="item.send_status" class="block text-amber-800">{{ item.send_status === 'unknown' ? '发送状态未知，请先核对' : item.send_status === 'sending' ? '发送中…' : '发送失败' }}</span>
          <span class="subject block truncate">{{ item.unreadable ? '内容不可用' : item.recipient || '待填写收件人' }}</span>
          <small class="block truncate">{{ item.is_reply ? '回复' : '新信' }} · {{ address(item.email_account_id) }}</small>
        </span>
      </button>
    </div>
    <footer v-if="pages > 1 && !loading && !failed" class="flex gap-3 items-center">
      第 {{ page.page }} 页，共 {{ pages }} 页
      <button class="icon ml-auto" aria-label="上一页" :disabled="page.page === 1 || busy" @click="navigate(page.page - 1)"><ChevronLeft/></button>
      <button class="icon" aria-label="下一页" :disabled="page.page >= pages || busy" @click="navigate(page.page + 1)"><ChevronRight/></button>
    </footer>
  </section>
  <slot/>
  <section class="reader flex flex-col" aria-label="草稿预览">
    <header>
      <button v-if="selected" class="icon" aria-label="返回草稿箱" @click="back"><ArrowLeft/></button>
      <FilePenLine v-else/>{{ selected?.is_reply ? '回复草稿' : '本地草稿' }}
      <button v-if="selected" class="icon ml-auto text-red-700!" aria-label="删除草稿" title="删除草稿" :disabled="busy || selected.send_status === 'sending'" @click="remove"><Trash2/></button>
    </header>
    <div v-if="!selected" class="notice">
      <FilePenLine/><h2>选择一份草稿</h2><p>可继续编辑、复制正文或删除草稿。</p>
    </div>
    <article v-else :key="selected.id" class="bg-white overflow-auto flex-1">
      <div class="letter">
        <p v-if="problem" class="mb-4 text-amber-800" role="alert">{{ problem }}</p>
        <p v-else-if="!draft" class="muted">正在打开草稿…</p>
        <template v-if="draft">
          <h2>{{ draft.content.subject || '（无主题）' }}</h2>
          <dl class="grid gap-2">
            <dt>发件人</dt><dd>{{ address(draft.email_account_id) }}</dd>
            <dt>收件人</dt><dd>{{ draft.content.to_addresses.join('、') || '待填写' }}</dd>
            <template v-if="draft.content.cc.length"><dt>抄送</dt><dd>{{ draft.content.cc.join('、') }}</dd></template>
            <dt>上次修改</dt><dd>{{ new Date(draft.updated_at + 'Z').toLocaleString('zh-CN') }}</dd>
          </dl>
          <p v-if="selected.send_status" class="mb-3 text-amber-800">{{ selected.send_message || '正在发送，请勿重复提交。' }}</p>
          <p v-if="selected.needs_review" class="mb-3 text-amber-800">原信或发件账户已变化，仍可复制正文。</p>
          <div class="flex gap-4 items-center mb-5">
            <button class="primary flex gap-2 items-center" :disabled="busy || selected.needs_review || selected.send_status === 'sending'" @click="edit"><PenLine/>继续编辑</button>
            <button class="flex gap-2 items-center text-[var(--accent)]" :disabled="!draft.content.body" @click="copy">
              <Check v-if="copied"/><Copy v-else/>{{ copied ? '已复制' : '复制正文' }}
            </button>
          </div>
          <p class="whitespace-pre-wrap text-base leading-loose" dir="auto">{{ draft.content.body || '（正文为空）' }}</p>
        </template>
      </div>
    </article>
  </section>
</template>

<style scoped>
article { container-type: inline-size; overflow-wrap: anywhere; }
.letter { max-width: 820px; margin: auto; padding: clamp(20px, 6cqw, 48px); }
h2 { font-size: 22px; font-weight: 650; line-height: 1.45; }
dl { grid-template-columns: max-content minmax(0, 1fr); column-gap: 18px; font-size: 13px;
  margin: 20px 0; padding-bottom: 20px; border-bottom: 1px solid var(--line); }
</style>
