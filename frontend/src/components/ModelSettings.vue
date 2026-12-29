<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { LockKeyhole, Sparkles, X } from '@lucide/vue'

const emit = defineEmits<{ close: [] }>()
const presets = [
  ['DeepSeek', 'https://api.deepseek.com', 'deepseek-flash'],
  ['OpenAI', 'https://api.openai.com/v1', 'gpt-4.1'],
  ['通义千问', 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-plus'],
  ['Gemini', 'https://generativelanguage.googleapis.com/v1beta/openai/', ''],
  ['Ollama · 本机', 'http://127.0.0.1:11434/v1', ''],
  ['自定义', '', ''],
]
type Settings = { revision: string; base_url: string; model: string }
const dialog = ref<HTMLDialogElement>()
const saved = ref<Settings | null>(null)
const provider = ref(0)
const url = ref(presets[0][1])
const model = ref(presets[0][2])
const key = ref('')
const busy = ref('读取')
const ready = ref(false)
const info = ref('')
const error = ref('')
const changed = (val: string) => !!saved.value && saved.value.base_url !== val.trim().replace(/\/+$/, '')
const isLocal = (val: string) => {
  try { return ['127.0.0.1', 'localhost', '[::1]'].includes(new URL(val).hostname) }
  catch { return false }
}
const endpoint = '/api/assistant/settings'

function clearStatus() {
  info.value = ''
  error.value = ''
}
function resetAddress() {
  key.value = ''
  clearStatus()
}
function preset() {
  url.value = presets[provider.value][1]
  model.value = presets[provider.value][2]
  resetAddress()
}
async function action(kind: '读取' | '保存' | '测试' | '清除') {
  if (!ready.value && kind !== '读取') return
  if (kind === '清除' && !confirm('清除本机模型配置和密钥，并关闭长期记忆？已存记忆会保留。')) return
  busy.value = kind
  clearStatus()
  try {
    const path = kind === '测试' ? '/test' : kind === '清除' ? '?revision=' + saved.value?.revision : ''
    const response = await fetch(endpoint + path, {
      method: { 读取: 'GET', 保存: 'PUT', 测试: 'POST', 清除: 'DELETE' }[kind],
      headers: { 'Content-Type': 'application/json', 'X-MailAgent': 'desktop' },
      body: kind === '读取' || kind === '清除' ? undefined : JSON.stringify({
        revision: saved.value?.revision ?? null, base_url: url.value.trim(), model: model.value.trim(),
        api_key: key.value.trim() || null,
      }),
    })
    const data = await response.json()
    if (!response.ok) {
      error.value = typeof data.detail === 'string' ? data.detail : '操作失败，请稍后重试'
      return
    }
    if (kind === '测试') {
      info.value = '连接成功，模型已返回 OK。测试不会保存修改。'
      return
    }
    key.value = ''
    saved.value = kind === '清除' ? null : data
    if (saved.value) {
      url.value = saved.value.base_url
      model.value = saved.value.model
      const index = presets.findIndex(p => p[1].replace(/\/+$/, '') === url.value)
      provider.value = index < 0 ? presets.length - 1 : index
    } else {
      provider.value = 0
      preset()
    }
    ready.value = true
    if (kind === '保存') info.value = '配置已保存。更换模型地址时需在「长期记忆」中重新确认。'
    if (kind === '清除') info.value = '已清除配置并关闭长期记忆开关。'
  } catch {
    error.value = '无法连接本机服务，请重新打开设置。'
  } finally {
    busy.value = ''
  }
}
onMounted(() => {
  dialog.value?.showModal()
  void action('读取')
})
</script>

<template>
  <dialog ref="dialog" aria-labelledby="model-heading" @cancel.prevent="!busy && emit('close')">
    <form @submit.prevent="action('保存')" @input="clearStatus">
      <div class="flex items-center gap-3">
        <Sparkles class="symbol"/><h2 id="model-heading">AI 模型设置</h2>
        <button class="icon ml-auto" type="button" aria-label="关闭设置" :disabled="!!busy"
          @click="emit('close')"><X/></button>
      </div>
      <fieldset :disabled="!!busy || !ready">
        <div class="pair">
          <label>服务商<select v-model="provider" @change="preset">
            <option v-for="(p, i) in presets" :key="p[0]" :value="i">{{ p[0] }}</option>
          </select></label>
          <label>模型名称<input v-model="model" required placeholder="输入模型 ID" spellcheck="false"></label>
        </div>
        <label>服务地址 · Base URL<input v-model="url" type="url" required spellcheck="false"
          placeholder="https://…" @input="resetAddress(); provider = presets.length - 1"></label>
        <label>API Key<input v-model="key" type="password" autocomplete="new-password" spellcheck="false"
          :required="!isLocal(url) && (!saved || changed(url))"
          :placeholder="saved && !changed(url) ? '留空保留原密钥' : isLocal(url) ? '本机服务无需密钥时可留空' : '输入当前服务的密钥'"></label>
        <p class="flex items-center gap-2"><LockKeyhole :size="15"/>密钥由当前 Windows 用户加密保存在本机。</p>
        <section>
          <strong>MCP 邮箱连接说明</strong>
          <p v-if="changed(url)">保存新地址会关闭长期记忆开关，请在「长期记忆」中重新确认新地址。</p>
          <p v-else>邮箱账户凭据由外部 <code>mcp-email-server</code> 独立管理（本机不再存储邮箱正文或授权码）。问答时通过标准 MCP 协议按需调用只读与草稿工具。</p>
        </section>
        <p>测试只发送「请只回答 OK」，可能产生少量费用。保存不会调用模型。</p>
      </fieldset>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-else-if="info" role="status" class="success">{{ info }}</p>
      <div class="actions flex items-center gap-3">
        <button v-if="saved" type="button" class="clear" :disabled="!!busy" @click="action('清除')">清除配置</button>
        <button type="button" class="test ml-auto" :disabled="!!busy || !ready" @click="action('测试')">
          {{ busy === '测试' ? '测试中…' : '测试连接' }}
        </button>
        <button class="primary" type="submit" :disabled="!!busy || !ready">保存配置</button>
      </div>
    </form>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(508px, calc(100vw - 24px)); max-height: 94dvh; border-radius: 18px;
  color: inherit; box-shadow: 0 20px 80px #132e2933; }
dialog::backdrop { background: #152f2b66; }
form { padding: clamp(16px, 4vw, 28px); }
.symbol, .success { color: var(--accent); }
h2 { font-weight: 650; font-size: 20px; }
.pair { display: grid; grid-template-columns: 2fr 3fr; gap: 12px; }
label { display: block; margin-top: 15px; font-size: 14px; font-weight: 550; min-width: 0; }
select, input:not([type=checkbox]) { display: block; width: 100%; margin-top: 6px; padding: 9px 10px;
  border: 1px solid #c6d6cf; border-radius: 9px; font-weight: 400; background: white; }
input:focus, select:focus { outline: 3px solid #e3f4ed; border-color: var(--accent); }
section { padding: 14px; background: #f2f7f4; border-radius: 10px; margin: 16px 0; font-size: 14px; }
p { color: var(--muted); font-size: 13px; margin-top: 8px; }
.error, .clear { color: #a23b2b; }
.actions { margin-top: 18px; font-size: 14px; flex-wrap: wrap; }
.test { padding: 8px 12px; border: 1px solid var(--line); border-radius: 9px; }
</style>
