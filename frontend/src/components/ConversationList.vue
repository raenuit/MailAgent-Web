<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { ChevronRight, MessageSquare, Plus, Trash2 } from '@lucide/vue'
import { ChatServiceError, deleteConversation, listConversations, loadConversation,
  type ConversationPage, type ConversationRow } from '../api/chat'

const props = defineProps<{ selected?: string, busy: boolean }>()
const emit = defineEmits<{ open: [page: ConversationPage], removed: [id: string], create: [] }>()
const rows = ref<ConversationRow[]>([])
const loading = ref(true)
const error = ref('')
const confirming = ref('')
const controller = new AbortController()
const date = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })

async function perform(work: () => Promise<void>) {
  loading.value = true
  error.value = ''
  try {
    await work()
  } catch (cause) {
    error.value = cause instanceof ChatServiceError ? cause.message : '本机服务连接失败，请重试。'
  } finally {
    loading.value = false
  }
}
function refresh() {
  confirming.value = ''
  return perform(async () => { rows.value = await listConversations(controller.signal) })
}
function open(id: string) {
  if (props.busy) return
  void perform(async () => {
    const page = await loadConversation(id, controller.signal)
    if (!controller.signal.aborted) emit('open', page)
  })
}
function remove(id: string) {
  void perform(async () => {
    await deleteConversation(id, controller.signal)
    rows.value = rows.value.filter(r => r.conversation_id !== id)
    confirming.value = ''
    emit('removed', id)
  })
}
onMounted(refresh)
onBeforeUnmount(() => controller.abort())
</script>

<template>
  <section aria-label="历史会话" class="history-list">
    <div class="actions">
      <h3>历史会话</h3>
      <button :disabled="loading || busy" @click="emit('create')"><Plus/>新会话</button>
    </div>
    <p v-if="busy" class="muted">正在回答，停止或完成后可切换会话。</p>
    <p v-if="error" role="alert">{{ error }} <button @click="refresh">刷新列表</button></p>
    <p v-if="loading" role="status">正在处理…</p>
    <p v-else-if="!rows.length && !error" class="muted">暂无历史。多轮对话的首个回答完成后，会话会显示在这里。</p>
    <article v-for="row in rows" :key="row.conversation_id" :class="{ selected: row.conversation_id === selected }">
      <div class="entry">
        <button class="open" :disabled="loading || busy" @click="open(row.conversation_id)">
          <MessageSquare/>
          <span class="truncate">{{ row.title }}
            <small>{{ row.conversation_id === selected ? '当前会话 · ' : '' }}{{ date.format(new Date(row.updated_at)) }}</small>
          </span>
          <ChevronRight class="ml-auto"/>
        </button>
        <button class="trash" :aria-label="'删除会话 ' + row.title" :disabled="loading"
          @click="confirming = row.conversation_id"><Trash2/></button>
      </div>
      <div v-if="confirming === row.conversation_id" class="confirm">
        <p>将停止该会话的生成并永久删除本机对话记录，不影响外部邮箱。</p>
        <button :disabled="loading" @click="confirming = ''">取消</button>
        <button :disabled="loading" @click="remove(row.conversation_id)">确认删除</button>
      </div>
    </article>
  </section>
</template>

<style scoped>
.history-list { flex: 1; min-height: 0; overflow: auto; padding: 18px 20px; }
.actions, .entry, .actions button, .open { display: flex; align-items: center; gap: 10px; }
.actions { justify-content: space-between; margin-bottom: 16px; }
.actions button, .open:hover, .selected, [role=alert] button { color: var(--accent); }
h3 { font-size: 16px; font-weight: 650; }
article { border-bottom: 1px solid var(--line); }
.selected { background: #eff8f4; border-radius: 10px; }
.open { flex: 1; min-width: 0; text-align: left; padding: 12px; }
small { display: block; color: var(--muted); margin-top: 4px; }
.lucide { width: 17px; height: 17px; flex-shrink: 0; }
.trash { padding: 12px; color: var(--muted); }
.trash:hover, .confirm, [role=alert] { color: #993e20; }
.confirm { font-size: 14px; padding: 12px; background: #fff5ee; border-radius: 9px; }
.confirm button { padding: 8px 12px; margin: 8px 8px 0 0; border: 1px solid; border-radius: 8px; }
.confirm button:last-child { background: #993e20; color: white; }
</style>
