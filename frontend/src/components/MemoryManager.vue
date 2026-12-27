<script setup lang="ts">
import DreamPanel from './DreamPanel.vue'
import { nextTick, onMounted, ref } from 'vue'
import { NotebookText, Pencil, Plus, RefreshCw, Trash2, X } from '@lucide/vue'
import { categories, memories, StaleMemory, type Draft, type MemoryItem, type Overview } from '../api/memory'

defineProps<{ demo: boolean }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement>()
const titleField = ref<HTMLInputElement>()
const state = ref<Overview>()
const draft = ref<Draft>()
const original = ref<MemoryItem>()
const stale = ref<MemoryItem>()
const busy = ref(false)
const error = ref('')
const notice = ref('')

function discard() {
  if (busy.value) return false
  if (draft.value) {
    const a = draft.value
    const b = original.value ?? { title: '', category: 'preference', content: '' }
    if ((a.title !== b.title || a.category !== b.category || a.content !== b.content)
      && !confirm('放弃尚未保存的修改？')) return false
  }
  draft.value = stale.value = undefined
  error.value = ''
  return true
}
function close() {
  if (discard()) dialog.value?.close()
}
async function run(request: () => Promise<Overview>, success = '') {
  if (busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try {
    state.value = await request()
    stale.value = undefined
    draft.value = undefined
    notice.value = success
  } catch (e) {
    if (e instanceof StaleMemory && draft.value) stale.value = e.current
    error.value = e instanceof Error && !(e instanceof TypeError || e instanceof SyntaxError)
      ? e.message : '连接中断，请刷新列表核对保存结果。'
  } finally {
    busy.value = false
  }
}
function reload() {
  if (discard()) void run(() => memories())
}
function toggle() {
  const { settings, base_url } = state.value!
  const offline = base_url === 'practice://offline'
  if (!settings.enabled) {
    if (!base_url) return
    const target = offline ? '离线模拟器仅在本机演示加载流程。'
      : '每次多轮问答会将全部未归档的长期记忆发送给以下模型服务：\n' + base_url
    if (!confirm(target + '\n包括以后新增的记忆。仅在你信任该服务时开启。是否继续？')) return
  }
  void run(() => memories('PUT', '/settings', {
    enabled: !settings.enabled, revision: settings.revision,
    confirmed_base_url: settings.enabled ? null : base_url,
  }), settings.enabled ? '已关闭，已有记忆已保留。' : '已开启，下次多轮提问生效。')
}
function start(item?: MemoryItem) {
  original.value = item
  draft.value = { title: item?.title ?? '', category: item?.category ?? 'preference', content: item?.content ?? '' }
  error.value = notice.value = ''
  void nextTick(() => titleField.value?.focus())
}
function path(item: MemoryItem) {
  return '/' + item.id + '?revision=' + item.revision
}
function save() {
  if (stale.value && !confirm('用当前表单内容替换上方显示的最新记忆？')) return
  const item = stale.value ?? original.value
  void run(() => memories(item ? 'PUT' : 'POST', item ? path(item) : '', draft.value), '记忆已保存。')
}
function restore(item: MemoryItem) {
  void run(() => memories('POST', '/' + item.id + '/restore?revision=' + item.revision), '已恢复，下次提问生效。')
}
function remove(item: MemoryItem) {
  if (confirm('删除「' + item.title + '」？删除后无法恢复，已有聊天记录不受影响。'))
    void run(() => memories('DELETE', path(item)), '记忆已删除。')
}
onMounted(() => {
  dialog.value?.showModal()
  reload()
})
</script>

<template>
  <dialog ref="dialog" aria-labelledby="memory-heading" @cancel.prevent="draft ? discard() : close()"
    @close="emit('close')">
    <div class="panel">
      <header>
        <NotebookText/><h1 id="memory-heading">长期记忆</h1>
        <button class="icon ml-auto" aria-label="刷新记忆列表" :disabled="busy" @click="reload"><RefreshCw/></button>
        <button class="icon" aria-label="关闭长期记忆窗口" :disabled="busy" @click="close"><X/></button>
      </header>
      <div v-if="state" class="intro">
        <div class="flex items-center gap-2">
          <strong>跨会话使用记忆</strong>
          <span class="ml-auto text-sm">{{ state.settings.enabled ? '已开启' : '已关闭' }}</span>
          <button class="switch" role="switch" aria-label="跨会话使用记忆" :aria-checked="state.settings.enabled"
            :disabled="busy || !!draft || !state.base_url" @click="toggle"></button>
        </div>
        <p>{{ demo ? '体验库独立保存，与正式邮箱隔离。' : '本机所有邮箱共享，关闭开关仍保留记录。' }}
          聊天只读记忆，AI 整理需单独启动并确认。单次问答不加载记忆。增删改从下一次提问生效，正在进行的问答仍可能发送旧内容。请勿记录密码或验证码。</p>
        <p v-if="!state.base_url">请先在 AI 模型设置中配置服务，再开启记忆。</p>
        <p v-else-if="state.base_url === 'practice://offline'">离线体验不连接云端。可在这里管理体验记忆。</p>
        <p v-else class="endpoint">开启后，多轮问答会将全部未归档记忆发送至 {{ state.base_url }}。更换服务地址后需重新确认。</p>
        <div class="flex justify-between text-sm">
          <span>{{ state.items.length }} 条记忆</span>
          <span>{{ state.used_bytes.toLocaleString() }} / {{ state.limit_bytes.toLocaleString() }} 字节</span>
        </div>
        <progress :max="state.limit_bytes" :value="state.used_bytes" aria-label="记忆容量"></progress>
      </div>
      <div v-if="error" class="feedback error" role="alert">{{ error }}</div>
      <div v-else-if="notice || busy" class="feedback" role="status">{{ busy ? '正在处理…' : notice }}</div>
      <div v-if="state" class="body">
        <DreamPanel v-if="state.settings.enabled" :offline="state.base_url === 'practice://offline'"
          v-show="!draft" :disabled="busy || !!draft" @refresh="reload"/>
        <form v-if="draft" @submit.prevent="save">
          <h2>{{ original ? '编辑记忆' : '添加记忆' }}</h2>
          <div v-if="stale" class="comparison" role="status">
            <strong>最新版本 · {{ stale.title }} · {{ categories[stale.category] }}</strong>
            <p>{{ stale.content }}</p>
            <small>下方保留了你的修改。请核对后再保存。</small>
          </div>
          <fieldset :disabled="busy">
            <div class="flex gap-3 flex-wrap">
              <label class="grow">标题
                <input ref="titleField" v-model="draft.title" required maxlength="100" placeholder="例如，意向城市"/>
              </label>
              <label>分类
                <select v-model="draft.category">
                  <option v-for="(name, key) in categories" :key="key" :value="key">{{ name }}</option>
                </select>
              </label>
            </div>
            <label>内容
              <textarea v-model="draft.content" required rows="5" maxlength="16384"
                placeholder="例如，找工作时优先考虑南京和苏州。"></textarea>
            </label>
            <div class="flex items-center justify-end gap-4">
              <button type="button" @click="discard">取消</button>
              <button type="submit" class="primary" :disabled="!draft.title.trim() || !draft.content.trim()">{{ stale ? '替换最新版本' : '保存记忆' }}</button>
            </div>
          </fieldset>
        </form>
        <template v-else>
          <div class="flex items-center justify-between">
            <h2>我的记忆</h2>
            <button class="primary flex items-center gap-1" :disabled="busy" @click="start()"><Plus/>添加记忆</button>
          </div>
          <p v-if="!state.items.length" class="blank">还没有记忆。可以先添加一条回答偏好或求职目标。</p>
          <article v-for="item in state.items" :key="item.id">
            <div class="flex items-center gap-1">
              <span class="tag">{{ categories[item.category] }}</span>
              <strong class="mr-auto">{{ item.title }}</strong>
              <button class="icon" :aria-label="'编辑 ' + item.title" :disabled="busy" @click="start(item)"><Pencil/></button>
              <button class="icon delete" :aria-label="'删除 ' + item.title" :disabled="busy" @click="remove(item)"><Trash2/></button>
            </div>
            <p>{{ item.content }}</p>
          </article>
          <details v-if="state.archived.length" class="mt-5">
            <summary class="cursor-pointer">已归档 · {{ state.archived.length }} 条（不会注入问答）</summary>
            <article v-for="item in state.archived" :key="item.id">
              <div class="flex items-center gap-2">
                <span class="tag">{{ categories[item.category] }}</span>
                <strong class="mr-auto">{{ item.title }}</strong>
                <button :disabled="busy" @click="restore(item)">恢复</button>
                <button class="icon delete" :disabled="busy" :aria-label="'删除 ' + item.title" @click="remove(item)"><Trash2/></button>
              </div>
              <p>{{ item.content }}</p>
            </article>
          </details>
        </template>
      </div>
    </div>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(600px, 94vw); max-height: 92dvh; border-radius: 18px; color: inherit;
  box-shadow: 0 18px 70px #16382c30; }
dialog::backdrop { background: #13373055; }
.panel { display: flex; flex-direction: column; max-height: 92dvh; overflow: auto; }
header { height: 60px; color: var(--accent); }
h1 { font-size: 18px; }
h2 { font-size: 16px; font-weight: 600; }
.intro { margin: 0 20px; background: #eff7f3; padding: 15px 17px; border-radius: 12px; flex: none; }
.comparison { background: #fdf5e6; padding: 12px; border-radius: 9px; margin-top: 10px; overflow-wrap: anywhere; }
.comparison p { white-space: pre-wrap; margin: 4px 0; }
.endpoint { overflow-wrap: anywhere; }
.intro p { color: #526b62; font-size: 13px; margin: 7px 0 12px; }
.switch { width: 38px; border-radius: 20px; background: #839790; padding: 3px; }
.switch::before { display: block; content: ''; width: 16px; height: 16px; background: white; border-radius: 50%; }
.switch[aria-checked=true] { background: var(--accent); }
.switch[aria-checked=true]::before { transform: translateX(16px); }
progress { display: block; width: 100%; height: 6px; margin-top: 6px; border: none; border-radius: 4px;
  overflow: hidden; background: #d6e6df; accent-color: var(--accent); }
progress::-webkit-progress-bar { background: #d6e6df; }
progress::-webkit-progress-value { background: var(--accent); border-radius: 4px; }
.body { padding: 20px; overflow-y: auto; min-height: 150px; }
.feedback { margin: 10px 20px 0; color: var(--accent); }
.error, .delete:hover { color: #ac3b29; }
.blank { padding: 32px 8px; text-align: center; color: var(--muted); }
article { border-top: 1px solid var(--line); margin-top: 14px; padding-top: 10px; overflow-wrap: anywhere; }
article p { white-space: pre-wrap; color: #51665f; }
.tag { background: #e5f3ed; color: var(--accent); padding: 2px 7px; border-radius: 6px; font-size: 12px;
  flex: none; margin-right: 4px; }
label { display: block; margin: 12px 0; }
input, select, textarea { display: block; width: 100%; padding: 9px; margin-top: 5px; border-radius: 8px;
  border: 1px solid #c9d7d1; outline-color: var(--accent); }
textarea { resize: vertical; }
@media (max-width: 450px), (max-height: 540px) {
  .body { overflow: visible; }
  .intro { margin: 0 12px; }
  .body { padding: 14px; }
  label { margin-bottom: 0; }
  textarea { margin-bottom: 12px; }
}
</style>
