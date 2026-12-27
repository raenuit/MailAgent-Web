<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
import { X, Eye, EyeOff, MailPlus, LoaderCircle, CircleAlert, LockKeyhole } from '@lucide/vue'
import { bindQQ, type Account } from '../api/emails'

const emit = defineEmits<{ close: [], bound: [account: Account] }>()
const modal = ref<HTMLDialogElement>()
const email = ref<HTMLInputElement>()
const code = ref<HTMLInputElement>()
const visible = ref(false)
const busy = ref(false)
const error = ref('')
let pending: AbortController | undefined

const errors: Record<string, string> = {
  400: '无法访问收件箱。请检查邮箱地址、授权码，并确认已开启 IMAP 服务。',
  403: '当前页面不能绑定邮箱，请在本机正式版中刷新后重试。',
  409: '邮箱已绑定或账户状态已变化，请关闭窗口并刷新列表。',
  422: '请检查邮箱地址和授权码格式。',
  500: '无法保存账户，请检查 Windows 用户环境和本地数据库。',
  502: 'QQ 邮箱服务响应异常，请稍后重试。',
  503: '连接邮箱超时或中断，请检查网络后重试。',
}

function close() {
  if (busy.value) return
  modal.value?.close()
  emit('close')
}

async function submit() {
  if (busy.value || !email.value || !code.value) return
  const address = email.value.value.trim().toLowerCase()
  if (!/^[1-9][0-9]{0,63}@qq\.com$/.test(address)) {
    error.value = '请使用数字 QQ 号对应的邮箱地址，例如 123456@qq.com。'
    email.value.focus()
    return
  }
  if (!/^[!-~]{1,128}$/.test(code.value.value)) {
    error.value = '请填写授权码，不要包含空格或中文字符。'
    code.value.focus()
    return
  }

  busy.value = true
  error.value = ''
  visible.value = false
  const request = pending = new AbortController()
  const timer = setTimeout(() => request.abort(), 45000)
  try {
    const result = bindQQ(address, code.value.value, request.signal)
    code.value.value = ''
    const account = await result
    if (pending === request) {
      modal.value?.close()
      emit('bound', account)
    }
  } catch (e) {
    error.value = (e instanceof Error && errors[e.message]) ||
      '未收到绑定结果，请检查本机服务并刷新账户列表后再试。'
  } finally {
    clearTimeout(timer)
    pending = undefined
    busy.value = false
  }
}

onMounted(() => modal.value?.showModal())
onBeforeUnmount(() => {
  pending?.abort()
  pending = undefined
  if (code.value) code.value.value = ''
  modal.value?.close()
})
</script>

<template>
  <dialog ref="modal" aria-labelledby="bind-title" @cancel.prevent="close">
    <form autocomplete="off" novalidate @submit.prevent="submit">
      <div class="flex items-center gap-3">
        <span class="symbol"><MailPlus/></span>
        <h2 id="bind-title">绑定 QQ 邮箱</h2>
        <button type="button" class="icon ml-auto" aria-label="关闭" :disabled="busy" @click="close"><X/></button>
      </div>
      <p class="intro">只读验证收件箱权限，本次不会导入邮件。</p>
      <label for="qq-address">邮箱地址</label>
      <input id="qq-address" ref="email" type="email" placeholder="123456@qq.com" required autofocus
        autocomplete="off" spellcheck="false" maxlength="254" :disabled="busy" @input="error = ''">
      <label for="qq-code">邮箱授权码</label>
      <div class="secret">
        <input id="qq-code" ref="code" :type="visible ? 'text' : 'password'" placeholder="请输入 IMAP 授权码"
          required autocomplete="new-password" spellcheck="false" autocapitalize="none" :disabled="busy"
          aria-describedby="code-help" @input="error = ''">
        <button type="button" class="icon" :aria-label="visible ? '隐藏授权码' : '显示授权码'"
          :disabled="busy" @click="visible = !visible"><EyeOff v-if="visible"/><Eye v-else/></button>
      </div>
      <details id="code-help">
        <summary>如何获取授权码？</summary>
        <p>登录 QQ 邮箱网页版，在设置中找到 IMAP 服务，按提示开启并生成授权码。请勿填写 QQ 登录密码或将授权码发到聊天中。</p>
      </details>
      <p v-if="error" class="error flex gap-2" role="alert"><CircleAlert/>{{ error }}</p>
      <p class="security flex items-center gap-2"><LockKeyhole/>授权码由当前 Windows 用户加密保存在本机。</p>
      <div class="actions flex justify-end gap-3">
        <button type="button" class="cancel" :disabled="busy" @click="close">取消</button>
        <button class="primary flex items-center gap-2" type="submit" :disabled="busy">
          <LoaderCircle v-if="busy" class="animate-spin"/>{{ busy ? '正在验证…' : '验证并绑定' }}
        </button>
      </div>
    </form>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(440px, calc(100vw - 28px)); max-height: 94dvh; border-radius: 20px;
  color: inherit; box-shadow: 0 20px 80px #132e2933; }
dialog::backdrop { background: #152f2b66; backdrop-filter: blur(3px); }
form { padding: clamp(20px, 5vw, 30px); }
.symbol { padding: 11px; background: #e3f4ed; color: var(--accent); border-radius: 12px; }
.symbol svg { width: 22px; height: 22px; }
h2 { font-size: 21px; font-weight: 650; }
.intro, details p, .security { color: var(--muted); font-size: 13px; margin-top: 12px; }
label { display: block; margin: 21px 0 7px; font-weight: 600; }
input { border: 1px solid #c6d6cf; border-radius: 9px; padding: 11px 13px; width: 100%; }
input:focus { outline: 3px solid #e3f4ed; border-color: var(--accent); }
.secret { position: relative; }
.secret input { padding-right: 48px; }
.secret .icon { position: absolute; right: 6px; top: 6px; }
summary { color: var(--accent); font-size: 13px; cursor: pointer; margin-top: 10px; }
.error { padding: 12px; font-size: 13px; margin-top: 16px; background: #fff1ec; color: #993b29; border-radius: 9px; }
.security { font-size: 12px; margin: 22px 0; }
.actions { border-top: 1px solid var(--line); padding-top: 20px; }
.cancel { border: 1px solid var(--line); padding: 8px 20px; border-radius: 9px; }
.cancel:hover { background: #f5f9f7; }
</style>
