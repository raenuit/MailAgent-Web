<script setup lang="ts">
import SendConfirmDialog from './SendConfirmDialog.vue'
import { ref, watch } from 'vue'
import { deleteDraft, loadDraft, undoDraft, type SavedDraft } from '../api/drafts'
import type { DraftLink } from '../api/chat'

const props = defineProps<{ link: DraftLink, disabled: boolean, revision: number }>()
const emit = defineEmits<{ open: [id: string], modify: [id: string], changed: [id: string, deleted: boolean] }>()
const draft = ref<SavedDraft>()
const checking = ref<SavedDraft>()
const pending = ref(false)
const error = ref('')
const note = ref('')

watch(() => [props.link.draft_id, props.revision], async (_, __, cleanup) => {
  const request = new AbortController()
  cleanup(() => request.abort())
  try {
    const latest = await loadDraft(props.link.draft_id, request.signal)
    if (!request.signal.aborted) {
      draft.value = latest
      error.value = ''
    }
  } catch {
    if (!request.signal.aborted) {
      draft.value = undefined
      error.value = '草稿已删除或无法打开'
    }
  }
}, { immediate: true })

async function change(remove: boolean) {
  const item = draft.value
  if (!item || pending.value || props.disabled) return
  if (remove && !confirm('删除这份本机草稿？删除后无法恢复。')) return
  pending.value = true
  try {
    if (remove) await deleteDraft(item)
    else {
      draft.value = await undoDraft(item)
      note.value = '已撤销上次 AI 修改'
    }
    emit('changed', item.id, remove)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '操作失败，请核对草稿箱。'
  } finally {
    pending.value = false
  }
}
</script>

<template>
  <section class="draft-card">
    <small>草稿 {{ link.ordinal }} · 本机草稿</small>
    <template v-if="draft">
      <button class="title" :disabled="disabled || pending" @click="emit('open', draft.id)">
        {{ draft.content.subject || '（无主题）' }}
      </button>
      <p>{{ draft.content.body.slice(0, 140) }}</p>
      <div>
        <button :disabled="disabled || pending" @click="emit('open', draft.id)">打开编辑</button>
        <button :disabled="disabled || pending" @click="emit('modify', draft.id)">继续改稿</button>
        <button v-if="draft.can_undo" :disabled="disabled || pending" @click="change(false)">撤销上次 AI 修改</button>
        <button :disabled="disabled || pending" @click="checking = draft">核对发送</button>
        <button class="remove" :disabled="disabled || pending" @click="change(true)">删除</button>
      </div>
    </template>
    <small v-if="error || note" role="status">{{ error || note }}</small>
    <SendConfirmDialog v-if="checking" :draft="checking" @close="checking = undefined"
      @sent="emit('changed', checking.id, true); checking = undefined"/>
  </section>
</template>

<style scoped>
.draft-card { margin: 10px 0; border: 1px solid #c9e3d8; border-radius: 12px; padding: 12px 16px; background: #f6fbf9; overflow-wrap: anywhere; }
small, p { color: var(--muted); font-size: 13px; }
.title { display: block; text-align: left; font-weight: 600; margin: 5px 0; }
p { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; white-space: pre-line; }
div { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 10px; color: var(--accent); font-size: 13px; }
.remove { margin-left: auto; color: #a23d35; }
</style>
