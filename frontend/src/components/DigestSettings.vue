<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { Bell, Clock, LoaderCircle, Play, X } from '@lucide/vue'
import {
  getDigestSettings,
  runDigestNow,
  saveDigestSettings,
  type DigestState,
} from '../api/digest'

const emit = defineEmits<{
  close: []
  openConversation: [id: string]
  updated: [state: DigestState]
}>()

const dialog = ref<HTMLDialogElement>()
const state = ref<DigestState | null>(null)
const enabled = ref(false)
const timeHhmm = ref('09:00')
const catchUp = ref(true)
const prompt = ref('')
const busy = ref('')
const info = ref('')
const error = ref('')
const notifPerm = ref<string>(typeof Notification === 'undefined' ? 'unsupported' : Notification.permission)
let pollTimer: number | undefined

function applyState(next: DigestState, syncForm = true) {
  state.value = next
  emit('updated', next)
  if (syncForm) {
    enabled.value = next.enabled
    timeHhmm.value = next.time_hhmm
    catchUp.value = next.catch_up
    prompt.value = next.prompt
  }
  if (next.running) {
    ensurePoll()
  } else {
    stopPoll()
  }
}

function stopPoll() {
  if (pollTimer !== undefined) {
    window.clearInterval(pollTimer)
    pollTimer = undefined
  }
}

function ensurePoll() {
  if (pollTimer !== undefined) return
  pollTimer = window.setInterval(async () => {
    try {
      const next = await getDigestSettings()
      const wasRunning = state.value?.running
      applyState(next, false)
      if (wasRunning && !next.running) {
        if (next.last_status === 'ok') info.value = '简报已生成，可点击下方「打开最新简报」查看。'
        else if (next.last_status === 'error') error.value = next.last_error || '生成简报失败'
      }
    } catch {}
  }, 2000)
}

async function load() {
  busy.value = '加载'
  error.value = ''
  try {
    applyState(await getDigestSettings(), true)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载设置失败'
  } finally {
    busy.value = ''
  }
}

async function onSave() {
  busy.value = '保存'
  info.value = ''
  error.value = ''
  try {
    const next = await saveDigestSettings({
      enabled: enabled.value,
      time_hhmm: timeHhmm.value || '09:00',
      catch_up: catchUp.value,
      prompt: prompt.value.trim(),
    })
    applyState(next, true)
    info.value = enabled.value
      ? `已保存：每天 ${next.time_hhmm} 自动检查今日新邮件并生成简报。`
      : '已保存并暂停每日定时简报。'
  } catch (e) {
    error.value = e instanceof Error ? e.message : '保存设置失败'
  } finally {
    busy.value = ''
  }
}

async function onRunNow() {
  busy.value = '触发'
  info.value = ''
  error.value = ''
  try {
    await runDigestNow()
    info.value = '已开始生成今日简报（将调用大模型和只读 MCP 工具，约需数秒到十几秒）…'
    const next = await getDigestSettings()
    applyState(next, false)
    ensurePoll()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '触发失败'
  } finally {
    busy.value = ''
  }
}

async function requestNotif() {
  if (typeof Notification === 'undefined') return
  try {
    notifPerm.value = await Notification.requestPermission()
  } catch {}
}

function restoreDefaultPrompt() {
  if (state.value?.default_prompt) {
    prompt.value = state.value.default_prompt
  }
}

function formatTime(utcText: string | null): string {
  if (!utcText) return '尚未运行'
  const dt = new Date(utcText)
  if (Number.isNaN(dt.getTime())) return utcText
  return dt.toLocaleString('zh-CN', { hour12: false })
}

onMounted(() => {
  dialog.value?.showModal()
  void load()
})

onBeforeUnmount(() => {
  stopPoll()
})
</script>

<template>
  <dialog ref="dialog" aria-labelledby="digest-heading" @cancel.prevent="!busy && emit('close')">
    <div class="panel">
      <div class="flex items-center gap-3">
        <Clock class="symbol"/>
        <h2 id="digest-heading">每日邮件简报</h2>
        <button class="icon ml-auto" type="button" aria-label="关闭定时简报" :disabled="!!busy"
          @click="emit('close')"><X/></button>
      </div>

      <section class="intro">
        <p class="muted">
          本机服务运行时，每天到点会自动新建一条「每日简报 · 日期」会话，调用大模型汇总近 24 小时新邮件（定时固定取昨天至今天的设定时刻，会消耗少量 API 费用）；
          结果自动保留可点击的小信封图标，点开就能查看原信。
        </p>
      </section>

      <form class="form" @submit.prevent="onSave">
        <fieldset :disabled="busy === '加载' || busy === '保存'">
          <label class="toggle-row">
            <input v-model="enabled" type="checkbox">
            <span><strong>启用每日定时简报</strong></span>
          </label>

          <div class="pair">
            <label>
              每天提醒时间（本地时间）
              <input v-model="timeHhmm" type="time" required>
            </label>
            <div class="notif-box">
              <span class="label">浏览器桌面通知</span>
              <div class="flex items-center gap-2 mt-1">
                <span class="pill" :class="{ ok: notifPerm === 'granted', bad: notifPerm === 'denied' }">
                  {{ notifPerm === 'granted' ? '已开启' : notifPerm === 'denied' ? '已阻止' : notifPerm === 'unsupported' ? '不支持' : '未开启' }}
                </span>
                <button v-if="notifPerm === 'default'" type="button" class="mini" @click="requestNotif">
                  <Bell :size="12"/> 开启通知
                </button>
              </div>
            </div>
          </div>

          <label class="chk-row">
            <input v-model="catchUp" type="checkbox">
            <span>启动服务（或保存开关）时若今天已过提醒时间且未运行，自动补跑一次</span>
          </label>

          <label>
            <span class="flex items-center justify-between">
              <span>简报指令（支持 <code>{start}</code>、<code>{end}</code>、<code>{since_date}</code>）</span>
              <button type="button" class="link-btn" @click="restoreDefaultPrompt">恢复默认</button>
            </span>
            <textarea v-model="prompt" rows="4" required maxlength="1000"></textarea>
          </label>
        </fieldset>

        <section v-if="state" class="status-box">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <strong>最近运行状态</strong>
            <span class="pill" :class="{ ok: state.last_status === 'ok', bad: state.last_status === 'error' }">
              <LoaderCircle v-if="state.running" :size="11" class="animate-spin"/>
              {{ state.running ? '生成中…' : state.last_status === 'ok' ? '成功' : state.last_status === 'error' ? '失败' : '尚未运行' }}
            </span>
          </div>
          <p class="muted small mt-1">
            上次运行：{{ formatTime(state.last_run_at) }}
            <template v-if="state.last_run_date"> · 上次定时日期：{{ state.last_run_date }}</template>
          </p>
          <p v-if="state.last_error" class="err small mt-1">{{ state.last_error }}</p>
          <button
            v-if="state.last_conversation_id"
            type="button"
            class="mini mt-2"
            @click="emit('openConversation', state.last_conversation_id)"
          >
            打开最新简报
          </button>
        </section>

        <p v-if="error" role="alert" class="err">{{ error }}</p>
        <p v-else-if="info" role="status" class="success">{{ info }}</p>

        <div class="actions">
          <button type="button" class="ghost" :disabled="!!busy || !!state?.running" @click="onRunNow">
            <Play :size="13"/>
            {{ state?.running ? '生成中…' : '立即运行一次' }}
          </button>
          <button type="submit" class="primary ml-auto" :disabled="busy === '加载' || busy === '保存'">
            {{ busy === '保存' ? '保存中…' : '保存设置' }}
          </button>
        </div>
      </form>
    </div>
  </dialog>
</template>

<style scoped>
dialog { margin: auto; width: min(560px, calc(100vw - 24px)); max-height: 92dvh; border-radius: 18px;
  color: inherit; box-shadow: 0 20px 80px #132e2933; overflow: auto; }
dialog::backdrop { background: #152f2b66; }
.panel { padding: clamp(16px, 4vw, 26px); }
.symbol, .success { color: var(--accent); font-size: 13px; }
h2 { font-weight: 650; font-size: 20px; }
.intro { padding: 10px 12px; background: #f2f7f4; border-radius: 10px; margin-top: 14px; font-size: 12px; line-height: 1.6; }
.form { margin-top: 16px; display: flex; flex-direction: column; gap: 12px; }
fieldset { display: flex; flex-direction: column; gap: 12px; border: 0; padding: 0; margin: 0; }
.toggle-row { display: flex; flex-direction: row; align-items: center; gap: 8px; font-size: 14px; cursor: pointer; }
.chk-row { display: flex; flex-direction: row; align-items: flex-start; gap: 8px; font-size: 12px; color: var(--muted); cursor: pointer; }
.chk-row input { margin-top: 2px; }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; align-items: end; }
@media (max-width: 520px) { .pair { grid-template-columns: 1fr; } }
label { display: flex; flex-direction: column; gap: 5px; font-size: 13px; }
.label { font-size: 13px; }
input[type="time"], textarea {
  border: 1px solid var(--line); border-radius: 9px; padding: 7px 10px; font-size: 13px; background: white;
}
textarea { resize: vertical; line-height: 1.6; font-family: inherit; }
.notif-box { display: flex; flex-direction: column; gap: 4px; }
.link-btn { font-size: 12px; color: var(--accent); text-decoration: underline; cursor: pointer; }
.status-box { padding: 10px 12px; border: 1px solid var(--line); border-radius: 10px; background: #fbfdfc; font-size: 13px; }
.pill { display: inline-flex; align-items: center; gap: 4px; font-size: 11px; padding: 2px 8px;
  border-radius: 99px; background: #e8eeeb; color: var(--muted); }
.pill.ok { background: #d8f1e6; color: #126450; }
.pill.bad { background: #fbeae7; color: #a23b2b; }
.mini { display: inline-flex; align-items: center; gap: 4px; padding: 4px 9px; border-radius: 7px;
  border: 1px solid var(--line); background: white; font-size: 12px; cursor: pointer; }
.mini:hover { background: #f2f7f4; }
.small { font-size: 12px; }
.err { color: #a23b2b; font-size: 13px; }
.actions { display: flex; align-items: center; gap: 10px; margin-top: 4px; flex-wrap: wrap; }
.ghost { display: inline-flex; align-items: center; gap: 5px; padding: 7px 12px;
  border: 1px solid var(--line); border-radius: 9px; font-size: 13px; background: white; cursor: pointer; }
.ghost:disabled { opacity: 0.55; cursor: not-allowed; }
.primary { padding: 7px 15px; border-radius: 9px; font-size: 13px; }
code { font-size: 11px; background: #e6efea; padding: 1px 4px; border-radius: 4px; }
</style>
