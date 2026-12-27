<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Trash2 } from '@lucide/vue'
import { removeMailbox, type Account } from '../api/emails'

const props = defineProps<{ box: Account }>()
const emit = defineEmits<{ close: [], removed: [account: Account, warning: string] }>()
const modal = ref<HTMLDialogElement>()
const deleteFiles = ref(false)
const busy = ref(false)
const error = ref('')

function close() {
  if (!busy.value) emit('close')
}

async function confirmRemoval() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const { cleanup_failed } = await removeMailbox(props.box.id, deleteFiles.value)
    const warning = cleanup_failed
      ? `有 ${cleanup_failed} 个附件无法清理，请检查 data/attachments/${props.box.id}/。`
      : ''
    emit('removed', props.box, warning)
  } catch (e) {
    error.value = e instanceof Error && !(e instanceof TypeError)
      ? e.message : '未收到结果，请刷新账户列表确认。'
    busy.value = false
  }
}
onMounted(() => modal.value?.showModal())
</script>

<template>
  <dialog ref="modal" aria-labelledby="remove-title" aria-describedby="remove-detail" @cancel.prevent="close">
    <h2 id="remove-title" class="flex items-center gap-3"><Trash2/>移除邮箱账户？</h2>
    <p class="address">{{ box.email }}</p>
    <p id="remove-detail">将删除本机保存的授权码、邮件、正文、关联草稿、附件记录、同步进度，以及包含此邮箱的整段本地 AI 会话（包括多邮箱会话）。QQ 邮箱服务器上的邮件和其他账户不受影响。</p>
    <label class="flex items-center gap-2">
      <input type="checkbox" v-model="deleteFiles" :disabled="busy">同时删除已下载的本地附件
    </label>
    <p v-if="deleteFiles" class="danger">原位置保存的修改也会丢失。文件将直接删除，无法从回收站恢复。</p>
    <p v-else>文件将保留在 data/attachments/{{ box.id }}/，移除后可通过文件资源管理器查看。</p>
    <p v-if="error" role="alert" class="danger mt-3">{{ error }}</p>
    <div class="flex justify-end gap-3 mt-6">
      <button :disabled="busy" autofocus @click="close">取消</button>
      <button :disabled="busy" class="confirm" @click="confirmRemoval">{{ busy ? '正在移除…' : '确认移除' }}</button>
    </div>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(440px, calc(100vw - 28px)); padding: clamp(20px, 5vw, 30px);
  border-radius: 20px; color: inherit; box-shadow: 0 20px 80px #132e2933; }
dialog::backdrop { background: #152f2b66; backdrop-filter: blur(3px); }
h2 { font-size: 21px; font-weight: 650; }
h2 svg, .danger { color: #a2362e; }
p { color: var(--muted); overflow-wrap: anywhere; line-height: 1.7; }
.address { color: inherit; margin: 14px 0 6px; font-weight: 600; }
label { cursor: pointer; font-weight: 600; border-top: 1px solid var(--line); padding-top: 16px; margin: 16px 0 6px; }
input { accent-color: #a2362e; width: 16px; height: 16px; }
button { padding: 8px 18px; border: 1px solid var(--line); border-radius: 9px; }
.confirm { background: #ad392f; color: white; border-color: transparent; }
.confirm:hover { background: #942f26; }
</style>
